"""Deploy the Grocery Hub integration and its Exito secret to a Home Assistant host.

The Home Assistant REST API cannot write to ``/config``, so this tool streams a
filtered tarball over SSH instead. It never puts secrets on the command line and
never prints their values (INV-3).

Examples:
    python3 -m tools.ha_deploy --host homeassistant.local --user hassio --dry-run
    python3 -m tools.ha_deploy --host homeassistant.local --user hassio \\
        --secrets-file ~/exito.json --restart
"""

from __future__ import annotations

import argparse
import io
import json
import shlex
import shutil
import subprocess
import sys
import tarfile
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Sequence

REPO_ROOT = Path(__file__).resolve().parents[1]
COMPONENT_DIR = REPO_ROOT / "custom_components" / "grocery_hub"
ARCNAME = "custom_components/grocery_hub"
DEFAULT_CONFIG_DIR = "/config"
# Kept outside custom_components so Home Assistant never tries to load a backup copy.
BACKUP_DIRNAME = ".grocery_hub_backup"
SECRET_KEYS = frozenset({"code_webhook_url", "code_webhook_token", "access_key_login"})


def _include(info: tarfile.TarInfo) -> tarfile.TarInfo | None:
    """Skip bytecode caches so the deployed tree stays clean."""
    parts = Path(info.name).parts
    if "__pycache__" in parts or info.name.endswith(".pyc"):
        return None
    return info


def build_payload() -> bytes:
    """Return a gzipped tarball of ``custom_components/grocery_hub``."""
    if not (COMPONENT_DIR / "manifest.json").is_file():
        raise FileNotFoundError(f"missing integration at {COMPONENT_DIR}")
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        archive.add(COMPONENT_DIR, arcname=ARCNAME, filter=_include)
    return buffer.getvalue()


def validate_secrets(raw: bytes) -> dict[str, str]:
    """Validate an ``exito.json`` payload without echoing any value."""
    try:
        parsed: Any = json.loads(raw)
    except ValueError as exc:
        raise ValueError("secrets file is not valid JSON") from exc
    if not isinstance(parsed, dict):
        raise ValueError("secrets file must contain a JSON object")
    unknown = set(parsed) - SECRET_KEYS
    if unknown:
        raise ValueError(f"unknown keys in secrets file: {', '.join(sorted(unknown))}")
    missing = SECRET_KEYS - set(parsed)
    if missing:
        raise ValueError(f"missing keys in secrets file: {', '.join(sorted(missing))}")
    for key, value in parsed.items():
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"secrets file key {key!r} must be a non-empty string")
    return {str(key): str(value) for key, value in parsed.items()}


def _ssh_base(
    host: str,
    user: str,
    port: int,
    identity: str | None,
    *,
    mac: str | None = None,
    ssh_options: Sequence[str] = (),
) -> list[str]:
    ssh = shutil.which("ssh")
    if ssh is None:
        raise RuntimeError("ssh is not installed")
    command = [ssh, "-p", str(port)]
    if identity:
        command.extend(["-i", identity])
    if mac:
        command.extend(["-m", mac])
    for option in ssh_options:
        command.extend(["-o", option])
    command.append(f"{user}@{host}")
    return command


def _paths(config_dir: str) -> dict[str, str]:
    """Return the remote paths used by deploy, secret write, and rollback."""
    config = shlex.quote(config_dir)
    backup_root = f"{config}/{BACKUP_DIRNAME}"
    return {
        "config": config,
        "component_root": f"{config}/custom_components",
        "target": f"{config}/custom_components/grocery_hub",
        "secrets": f"{config}/grocery_hub/secrets",
        "secret_file": f"{config}/grocery_hub/secrets/exito.json",
        "backup_root": backup_root,
        "component_backup": f"{backup_root}/component",
        "secret_backup": f"{backup_root}/exito.json",
    }


def build_extract_command(config_dir: str) -> str:
    """Build the remote shell command for staging, backup, and atomic swap.

    The previous component is moved to ``.grocery_hub_backup/component`` (not
    deleted) so a failed ``ha core check`` can be rolled back.
    """
    p = _paths(config_dir)
    staging = f"{p['component_root']}/.grocery_hub.staging.$$"
    return (
        f"mkdir -p {p['component_root']} {p['secrets']} {p['backup_root']} && "
        f"chmod 700 {p['secrets']} && "
        f"rm -rf {staging} && mkdir -p {staging} && "
        f"tar -xzf - -C {staging} --strip-components=2 && "
        f"rm -rf {p['component_backup']} && "
        f"{{ if [ -e {p['target']} ]; then mv {p['target']} {p['component_backup']}; fi; }} && "
        f"mv {staging} {p['target']} || "
        f"{{ rm -rf {staging}; "
        f"if [ ! -e {p['target']} ] && [ -e {p['component_backup']} ]; then "
        f"mv {p['component_backup']} {p['target']}; fi; exit 1; }}"
    )


def build_secret_command(config_dir: str) -> str:
    """Build the remote command that backs up and rewrites ``exito.json`` at 0600."""
    p = _paths(config_dir)
    backup = (
        f"{{ if [ -e {p['secret_file']} ]; then "
        f"cp -p {p['secret_file']} {p['secret_backup']}; fi; }}"
    )
    return (
        f"mkdir -p {p['backup_root']} && {backup} && "
        f"cat > {p['secret_file']} && chmod 600 {p['secret_file']}"
    )


def build_rollback_command(config_dir: str) -> str:
    """Build the remote command that restores the previous component and secret."""
    p = _paths(config_dir)
    return (
        "status=0; "
        f"if [ -d {p['component_backup']} ]; then rm -rf {p['target']} && "
        f"mv {p['component_backup']} {p['target']} && echo restored_previous_component; "
        f"else echo no_component_backup >&2; status=1; fi; "
        f"if [ -e {p['secret_backup']} ]; then mv {p['secret_backup']} {p['secret_file']} && "
        f"chmod 600 {p['secret_file']} && echo restored_previous_secret; fi; "
        "exit $status"
    )


def _run(command: list[str], *, payload: bytes | None = None) -> None:
    # The host/user/port come from the operator, exactly like running ssh by hand.
    subprocess.run(command, input=payload, check=True)  # noqa: S603


def deploy(
    host: str,
    user: str,
    *,
    port: int = 22,
    identity: str | None = None,
    mac: str | None = None,
    ssh_options: Sequence[str] = (),
    config_dir: str = DEFAULT_CONFIG_DIR,
    secrets_file: Path | None = None,
    restart: bool = False,
    rollback: bool = False,
    skip_check: bool = False,
    dry_run: bool = False,
) -> int:
    """Copy the component (and optional secret) to the host, then optionally restart."""
    ssh = _ssh_base(host, user, port, identity, mac=mac, ssh_options=ssh_options)

    if rollback:
        if dry_run:
            print(f"would restore the previous deployment on {user}@{host}:{config_dir}")
            print("would run: ha core check")
            return 0
        _run([*ssh, build_rollback_command(config_dir)])
        _run([*ssh, "ha core check"])
        print("rolled back to the previous deployment; config check passed")
        return 0

    payload = build_payload()
    secret_payload: bytes | None = None
    if secrets_file is not None:
        raw = Path(secrets_file).read_bytes()
        validate_secrets(raw)
        secret_payload = raw

    extract = build_extract_command(config_dir)

    if dry_run:
        print(f"would upload {len(payload)} bytes of {ARCNAME} to {user}@{host}:{config_dir}")
        if secret_payload is not None:
            target = f"{config_dir}/grocery_hub/secrets/exito.json"
            print(f"would write {len(secret_payload)} bytes to {target} (previous kept as backup)")
        print(
            f"would run: {'skip ha core check' if skip_check else 'ha core check'}"
            f"{' && ha core restart' if restart else ''}"
        )
        if not skip_check:
            print("on check failure: would restore the previous component and secret")
        return 0

    _run([*ssh, extract], payload=payload)
    print(f"uploaded {ARCNAME} to {user}@{host}:{config_dir}")
    if secret_payload is not None:
        _run([*ssh, build_secret_command(config_dir)], payload=secret_payload)
        print("wrote grocery_hub/secrets/exito.json (0600)")

    if not skip_check:
        try:
            _run([*ssh, "ha core check"])
        except subprocess.CalledProcessError:
            print("config check failed; restoring the previous deployment", file=sys.stderr)
            try:
                _run([*ssh, build_rollback_command(config_dir)])
                print("rollback complete", file=sys.stderr)
            except subprocess.CalledProcessError as rollback_exc:
                print(f"rollback also failed: {rollback_exc}", file=sys.stderr)
            raise

    if restart:
        _run([*ssh, "ha core restart"])
        print("restarted Home Assistant Core")
    elif skip_check:
        print("uploaded without running ha core check; validate with HA/OpenCode before restart")
    else:
        print("config check passed; restart Core or reload the Grocery Hub entry")
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    """Parse CLI arguments and run the deployment."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--host", required=True, help="Home Assistant host or IP")
    parser.add_argument("--user", required=True, help="SSH user (the SSH add-on user)")
    parser.add_argument("--port", type=int, default=22)
    parser.add_argument("--identity", help="SSH private key path")
    parser.add_argument("--mac", help="SSH MAC algorithm (-m), e.g. hmac-sha2-512-etm@openssh.com")
    parser.add_argument(
        "--ssh-option",
        action="append",
        default=[],
        help="Extra SSH -o option (may be passed multiple times)",
    )
    parser.add_argument("--config-dir", default=DEFAULT_CONFIG_DIR)
    parser.add_argument(
        "--secrets-file",
        type=Path,
        help="local exito.json to install at <config>/grocery_hub/secrets/exito.json",
    )
    parser.add_argument(
        "--restart", action="store_true", help="restart Core after the config check"
    )
    parser.add_argument(
        "--rollback",
        action="store_true",
        help="restore the component/secret backed up by the previous deploy",
    )
    parser.add_argument(
        "--skip-check",
        action="store_true",
        help="skip `ha core check` (e.g. when SSH user lacks a Supervisor API token)",
    )
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)

    try:
        return deploy(
            args.host,
            args.user,
            port=args.port,
            identity=args.identity,
            mac=args.mac,
            ssh_options=args.ssh_option,
            config_dir=args.config_dir,
            secrets_file=args.secrets_file,
            restart=args.restart,
            rollback=args.rollback,
            skip_check=args.skip_check,
            dry_run=args.dry_run,
        )
    except (OSError, RuntimeError, ValueError, subprocess.CalledProcessError) as exc:
        print(f"deploy failed: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
