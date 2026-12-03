"""Tests for the SSH deployment helper (no network, no secrets)."""

from __future__ import annotations

import io
import json
import tarfile

import pytest
from tools import ha_deploy
from tools.ha_deploy import (
    build_extract_command,
    build_payload,
    build_rollback_command,
    build_secret_command,
    main,
    validate_secrets,
)


def test_payload_excludes_bytecode_and_packages_the_component() -> None:
    with tarfile.open(fileobj=io.BytesIO(build_payload()), mode="r:gz") as archive:
        names = archive.getnames()

    assert "custom_components/grocery_hub/manifest.json" in names
    assert "custom_components/grocery_hub/translations/en.json" in names
    assert "custom_components/grocery_hub/brand/icon.png" in names
    assert not [name for name in names if "__pycache__" in name or name.endswith(".pyc")]


def test_validate_secrets_accepts_the_documented_shape() -> None:
    payload = json.dumps(
        {
            "code_webhook_url": "http://n8n.local:5678/webhook/grocery-hub-exito-access-key",
            "code_webhook_token": "dummy-token",
            "access_key_login": "owner@example.com",
        }
    ).encode()

    parsed = validate_secrets(payload)

    assert parsed["access_key_login"] == "owner@example.com"


@pytest.mark.parametrize(
    "payload",
    [
        b"not json",
        b"[]",
        b"{}",
        json.dumps({"code_webhook_url": "http://n8n.local/webhook", "unexpected": "x"}).encode(),
        json.dumps(
            {
                "code_webhook_url": "",
                "code_webhook_token": "dummy-token",
                "access_key_login": "owner@example.com",
            }
        ).encode(),
    ],
)
def test_validate_secrets_rejects_invalid_payloads(payload: bytes) -> None:
    with pytest.raises(ValueError, match=r"secrets file|unknown keys"):
        validate_secrets(payload)


def test_build_extract_command_backs_up_before_atomic_swap() -> None:
    cmd = build_extract_command("/config")
    assert "/config/custom_components/.grocery_hub.staging.$$" in cmd
    assert "--strip-components=2" in cmd
    # The live tree is moved into the backup (not deleted) before the swap.
    assert (
        "mv /config/custom_components/grocery_hub /config/.grocery_hub_backup/component"
    ) in cmd
    assert "rm -rf /config/.grocery_hub_backup/component" in cmd
    assert (
        "mv /config/custom_components/.grocery_hub.staging.$$ "
        "/config/custom_components/grocery_hub"
    ) in cmd
    # A failed swap restores the backup instead of leaving no integration behind.
    assert "mv /config/.grocery_hub_backup/component" in cmd.split("||")[-1]
    # Backups live outside custom_components so HA never loads them as integrations.
    assert "/config/custom_components/.grocery_hub_backup" not in cmd


def test_build_secret_command_backs_up_the_previous_secret() -> None:
    cmd = build_secret_command("/config")
    assert (
        "cp -p /config/grocery_hub/secrets/exito.json /config/.grocery_hub_backup/exito.json"
    ) in cmd
    assert "chmod 600 /config/grocery_hub/secrets/exito.json" in cmd


def test_build_rollback_command_restores_component_and_secret() -> None:
    cmd = build_rollback_command("/config")
    assert (
        "mv /config/.grocery_hub_backup/component /config/custom_components/grocery_hub"
    ) in cmd
    assert (
        "mv /config/.grocery_hub_backup/exito.json /config/grocery_hub/secrets/exito.json"
    ) in cmd
    assert "exit $status" in cmd


def test_deploy_rolls_back_when_config_check_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    commands: list[str] = []

    def _fail_on_check(command: list[str], *, payload: bytes | None = None) -> None:
        del payload
        commands.append(command[-1])
        if command[-1] == "ha core check":
            raise ha_deploy.subprocess.CalledProcessError(1, command)

    monkeypatch.setattr(ha_deploy.shutil, "which", lambda name: "/usr/bin/ssh")
    monkeypatch.setattr(ha_deploy, "_run", _fail_on_check)

    with pytest.raises(ha_deploy.subprocess.CalledProcessError):
        ha_deploy.deploy("homeassistant.local", "hassio")

    assert "restored_previous_component" in commands[-1]
    assert commands[0].startswith("mkdir -p /config/custom_components")


def test_main_forwards_mac_and_ssh_options(monkeypatch: pytest.MonkeyPatch) -> None:
    recorded: list[tuple[list[str], bytes | None]] = []

    monkeypatch.setattr(ha_deploy.shutil, "which", lambda name: "/usr/bin/ssh")
    monkeypatch.setattr(
        ha_deploy,
        "_run",
        lambda command, *, payload=None: recorded.append((list(command), payload)),
    )

    rc = main(
        [
            "--host",
            "homeassistant.local",
            "--user",
            "hassio",
            "--mac",
            "hmac-sha2-512-etm@openssh.com",
            "--ssh-option",
            "StrictHostKeyChecking=accept-new",
            "--ssh-option",
            "ConnectTimeout=10",
        ]
    )

    assert rc == 0
    assert len(recorded) == 2
    extract_cmd, extract_payload = recorded[0]
    assert extract_payload is not None
    assert extract_cmd[:8] == [
        "/usr/bin/ssh",
        "-p",
        "22",
        "-m",
        "hmac-sha2-512-etm@openssh.com",
        "-o",
        "StrictHostKeyChecking=accept-new",
        "-o",
    ]
    assert "ConnectTimeout=10" in extract_cmd
    assert "hassio@homeassistant.local" in extract_cmd
    assert ".grocery_hub.staging.$$" in extract_cmd[-1]
    assert recorded[1][0][-1] == "ha core check"


def test_main_skip_check_skips_ha_core_check(monkeypatch: pytest.MonkeyPatch) -> None:
    recorded: list[list[str]] = []
    monkeypatch.setattr(ha_deploy.shutil, "which", lambda name: "/usr/bin/ssh")
    monkeypatch.setattr(
        ha_deploy,
        "_run",
        lambda command, *, payload=None: recorded.append(list(command)),
    )

    rc = main(["--host", "homeassistant.local", "--user", "hassio", "--skip-check"])
    assert rc == 0
    assert len(recorded) == 1
    assert ".grocery_hub.staging.$$" in recorded[0][-1]
