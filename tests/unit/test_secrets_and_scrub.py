"""Unit tests for core/secrets.py and tools/scrub.py (INV-3, §16)."""

from __future__ import annotations

import json
import logging
from typing import TYPE_CHECKING

import pytest
from custom_components.grocery_hub.core.secrets import (
    REDACTED_PLACEHOLDER,
    RedactedSecret,
    RedactingLogFilter,
    SecretsLoader,
    redact_text,
)
from tools import scrub

if TYPE_CHECKING:
    from pathlib import Path

pytestmark = pytest.mark.unit


def test_redacted_secret_never_leaks() -> None:
    secret = RedactedSecret("super-secret-password-987")
    assert "super-secret" not in str(secret)
    assert "super-secret" not in repr(secret)
    assert "super-secret" not in f"{secret}"
    assert str(secret) == REDACTED_PLACEHOLDER
    assert secret.reveal() == "super-secret-password-987"
    assert secret == RedactedSecret("super-secret-password-987")
    assert secret != "super-secret-password-987"


def test_secrets_loader_from_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    login_file = tmp_path / "login"
    login_file.write_text(
        "# comment\nowner@example.test:SecretPass123!\nAPI_TOKEN=tok_abc_999\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("GROCERY_SECRETS_DIR", str(tmp_path))

    loader = SecretsLoader.from_env()
    lines = loader.load_secret_lines("login")
    assert len(lines) == 2
    assert all(isinstance(s, RedactedSecret) for s in lines)
    assert "SecretPass123!" not in repr(lines)

    kv = loader.load_kv("login")
    assert kv["API_TOKEN"].reveal() == "tok_abc_999"
    assert "tok_abc_999" not in str(kv)

    tokens = loader.load_tokens_for_scrubbing(("login",))
    revealed = {t.reveal() for t in tokens}
    assert "SecretPass123!" in revealed
    assert "tok_abc_999" in revealed


def test_redacting_log_filter_scrubs_records(caplog: pytest.LogCaptureFixture) -> None:
    logger = logging.getLogger("grocery_hub.test.redaction")
    logger.setLevel(logging.INFO)
    log_filter = RedactingLogFilter(extra_secrets=[RedactedSecret("MyTopSecretToken!")])
    logger.addFilter(log_filter)
    try:
        with caplog.at_level(logging.INFO, logger=logger.name):
            logger.info(
                "Authorization: Bearer abc.def.ghi\nemail=%s secret=%s",
                "buyer@example.com",
                "MyTopSecretToken!",
            )
    finally:
        logger.removeFilter(log_filter)

    record = caplog.records[-1]
    formatted = record.getMessage()
    assert "abc.def.ghi" not in formatted
    assert "buyer@example.com" not in formatted
    assert "MyTopSecretToken!" not in formatted
    assert "[EMAIL_REDACTED]" in formatted
    assert REDACTED_PLACEHOLDER in formatted


def test_redact_text_preserves_cop_prices_postal_codes_and_ean() -> None:
    sample = (
        "Authorization: Bearer jwt-secret-123\n"
        "Set-Cookie: VtexIdclientAutCookie_exito=secretcookieval; Path=/; HttpOnly\n"
        "URL: https://www.exito.com/api?token=urltok123&postalCode=050021\n"
        "Contact: user.name@correo.co / +57 310 555 0199 / 3001234567\n"
        "Address: Calle 10 # 43E-25 Apto 401, postalCode: 050021\n"
        "Card: 4532-0151-1283-0366\n"
        'Product: {"ean": "7702001053216", "price": "$12.500", "postalCode": "110111"}\n'
    )
    cleaned = redact_text(sample)

    assert "jwt-secret-123" not in cleaned
    assert "secretcookieval" not in cleaned
    assert "urltok123" not in cleaned
    assert "user.name@correo.co" not in cleaned
    assert "310 555 0199" not in cleaned
    assert "3001234567" not in cleaned
    assert "Calle 10" not in cleaned
    assert "4532-0151-1283-0366" not in cleaned

    # Preserved safe values:
    assert "050021" in cleaned
    assert "110111" in cleaned
    assert "$12.500" in cleaned
    assert "7702001053216" in cleaned


def test_scrub_json_preserves_vtex_fields_eans_and_image_versions() -> None:
    vtex_sample = {
        "ean": "7700304855339",
        "referenceId": [{"Key": "RefId", "Value": "7700304855339"}],
        "messages": [{"code": "cannotBeDelivered", "text": "Item cannot be delivered"}],
        "imageUrl": "https://d1tiendas.vteximg.com.br/arquivos/ids/123/img.jpg?v=639294918798900000",
        "postalCode": "050021",
        "card_unformatted": "4532015112830366",
    }
    scrubbed = scrub.scrub_json_data(vtex_sample)
    assert scrubbed["ean"] == "7700304855339"
    assert scrubbed["referenceId"] == [{"Key": "RefId", "Value": "7700304855339"}]
    assert scrubbed["messages"][0]["code"] == "cannotBeDelivered"
    assert (
        scrubbed["imageUrl"]
        == "https://d1tiendas.vteximg.com.br/arquivos/ids/123/img.jpg?v=639294918798900000"
    )
    assert scrubbed["postalCode"] == "050021"
    assert scrubbed["card_unformatted"] == "[CARD_REDACTED]"


def test_scrub_har_and_cli(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    secrets_file = tmp_path / "login.secret"
    secrets_file.write_text("custom_secret_phrase_xyz\n", encoding="utf-8")

    har_payload = {
        "log": {
            "entries": [
                {
                    "request": {
                        "url": "https://www.exito.com/api/orders?access_token=abc999&postalCode=050021",
                        "headers": [
                            {"name": "Authorization", "value": "Bearer super-bearer"},
                            {"name": "Cookie", "value": "VtexIdclientAutCookie_exito=xyz"},
                            {"name": "User-Agent", "value": "Mozilla/5.0"},
                        ],
                        "queryString": [
                            {"name": "access_token", "value": "abc999"},
                            {"name": "postalCode", "value": "050021"},
                        ],
                        "cookies": [{"name": "session", "value": "sess-123"}],
                    },
                    "response": {
                        "headers": [
                            {"name": "Set-Cookie", "value": "sid=secret; HttpOnly"},
                        ],
                        "content": {
                            "text": json.dumps(
                                {
                                    "email": "cliente@test.co",
                                    "phone": "+57 300 555 1234",
                                    "street": "Carrera 43A # 1-50",
                                    "postalCode": "050021",
                                    "note": "custom_secret_phrase_xyz",
                                }
                            )
                        },
                    },
                }
            ]
        }
    }

    har_path = tmp_path / "capture.har"
    out_path = tmp_path / "capture.scrubbed.har"
    har_path.write_text(json.dumps(har_payload), encoding="utf-8")

    # --check fails before scrubbing
    assert scrub.main([str(har_path), "--secrets-file", str(secrets_file), "--check"]) == 1

    # Scrub to output file
    exit_code = scrub.main(
        [
            str(har_path),
            "--secrets-file",
            str(secrets_file),
            "-o",
            str(out_path),
        ]
    )
    assert exit_code == 0
    captured = capsys.readouterr()
    assert "custom_secret_phrase_xyz" not in captured.out
    assert "custom_secret_phrase_xyz" not in captured.err

    scrubbed_text = out_path.read_text(encoding="utf-8")
    for leak in (
        "super-bearer",
        "abc999",
        "sess-123",
        "sid=secret",
        "cliente@test.co",
        "300 555 1234",
        "Carrera 43A",
        "custom_secret_phrase_xyz",
    ):
        assert leak not in scrubbed_text

    assert "050021" in scrubbed_text
    assert "Mozilla/5.0" in scrubbed_text

    # --check passes after scrubbing (both file and directory)
    assert scrub.main([str(out_path), "--secrets-file", str(secrets_file), "--check"]) == 0
    har_path.unlink()
    assert scrub.main([str(tmp_path), "--secrets-file", str(secrets_file), "--check"]) == 0
