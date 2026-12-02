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


def build_extract_command(config_dir: str) -> str:
    """Build the remote shell command for atomic component staging and swap."""
    config = shlex.quote(config_dir)
    comp_root = f"{config}/custom_components"
    target = f"{comp_root}/grocery_hub"
    staging = f"{comp_root}/.grocery_hub.staging.$$"
    secrets = f"{config}/grocery_hub/secrets"
    return (
        f"mkdir -p {comp_root} {secrets} && "
        f"chmod 700 {secrets} && "
        f"rm -rf {staging} && mkdir -p {staging} && "
        f"(tar -xzf - -C {staging} --strip-components=2 && "
        f"rm -rf {target} && mv {staging} {target}) || "
        f"(rm -rf {staging}; exit 1)"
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
    dry_run: bool = False,
) -> int:
    """Copy the component (and optional secret) to the host, then optionally restart."""
    payload = build_payload()
    secret_payload: bytes | None = None
    if secrets_file is not None:
        raw = Path(secrets_file).read_bytes()
        validate_secrets(raw)
        secret_payload = raw

    config = shlex.quote(config_dir)
    ssh = _ssh_base(host, user, port, identity, mac=mac, ssh_options=ssh_options)
    extract = build_extract_command(config_dir)
    write_secret = (
        f"cat > {config}/grocery_hub/secrets/exito.json && "
        f"chmod 600 {config}/grocery_hub/secrets/exito.json"
    )

    if dry_run:
        print(f"would upload {len(payload)} bytes of {ARCNAME} to {user}@{host}:{config_dir}")
        if secret_payload is not None:
            target = f"{config_dir}/grocery_hub/secrets/exito.json"
            print(f"would write {len(secret_payload)} bytes to {target}")
        print(f"would run: ha core check{' && ha core restart' if restart else ''}")
        return 0

    _run([*ssh, extract], payload=payload)
    print(f"uploaded {ARCNAME} to {user}@{host}:{config_dir}")
    if secret_payload is not None:
        _run([*ssh, write_secret], payload=secret_payload)
        print("wrote grocery_hub/secrets/exito.json (0600)")

    _run([*ssh, "ha core check"])
    if restart:
        _run([*ssh, "ha core restart"])
        print("restarted Home Assistant Core")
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
            dry_run=args.dry_run,
        )
    except (OSError, RuntimeError, ValueError, subprocess.CalledProcessError) as exc:
        print(f"deploy failed: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
