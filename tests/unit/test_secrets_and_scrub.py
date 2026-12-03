"""Unit tests for core/secrets.py and tools/scrub.py (INV-3, §16)."""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime
from typing import TYPE_CHECKING

import pytest
from custom_components.grocery_hub.core.secrets import (
    REDACTED_PLACEHOLDER,
    CookieMetadata,
    RedactedSecret,
    RedactingLogFilter,
    SecretsLoader,
    inspect_cookie_file,
    load_cookie_file,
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


def test_load_cookie_file_netscape_with_httponly_and_expiry(tmp_path: Path) -> None:
    now = datetime(2026, 12, 2, 12, 0, tzinfo=UTC)
    future_ts = int(datetime(2026, 12, 3, 12, 0, tzinfo=UTC).timestamp())
    past_ts = int(datetime(2026, 12, 1, 12, 0, tzinfo=UTC).timestamp())

    netscape_file = tmp_path / "synthetic_cookies.txt"
    netscape_file.write_text(
        "# Netscape HTTP Cookie File\n"
        f".exito.com\tTRUE\t/\tTRUE\t{future_ts}\tcf_clearance\tcf-secret-token=123\n"
        f"#HttpOnly_.exito.com\tTRUE\t/\tTRUE\t{future_ts}\tVtexIdclientAutCookie_exito\tvtex-auth-secret\n"
        f".exito.com\tTRUE\t/\tFALSE\t{past_ts}\told_cookie\tstale-secret\n"
        ".exito.com\tTRUE\t/\tFALSE\t0\tsession_cookie\tsess-secret\n",
        encoding="utf-8",
    )

    fmt, meta = inspect_cookie_file(netscape_file, now=now)
    assert fmt == "netscape"
    assert len(meta) == 4
    assert all(isinstance(m, CookieMetadata) for m in meta)
    assert "cf-secret-token=123" not in repr(meta)
    assert "vtex-auth-secret" not in repr(meta)
    assert meta[0].name == "cf_clearance"
    assert meta[0].is_expired is False
    assert meta[1].name == "VtexIdclientAutCookie_exito"
    assert meta[1].http_only is True
    assert meta[2].name == "old_cookie"
    assert meta[2].is_expired is True
    assert meta[3].name == "session_cookie"
    assert meta[3].expires_at is None
    assert meta[3].is_expired is False

    all_cookies = load_cookie_file(netscape_file, now=now)
    assert set(all_cookies) == {
        "cf_clearance",
        "VtexIdclientAutCookie_exito",
        "old_cookie",
        "session_cookie",
    }
    assert all(isinstance(v, RedactedSecret) for v in all_cookies.values())
    assert "cf-secret-token=123" not in str(all_cookies)
    assert "vtex-auth-secret" not in repr(all_cookies)
    assert all_cookies["cf_clearance"].reveal() == "cf-secret-token=123"

    valid_only = load_cookie_file(netscape_file, skip_expired=True, now=now)
    assert "old_cookie" not in valid_only
    assert valid_only["VtexIdclientAutCookie_exito"].reveal() == "vtex-auth-secret"


def test_load_cookie_file_json_list_json_dict_and_header(tmp_path: Path) -> None:
    now = datetime(2026, 12, 2, 12, 0, tzinfo=UTC)
    future_ts = datetime(2026, 12, 3, 12, 0, tzinfo=UTC).timestamp()

    json_list_file = tmp_path / "cookies_list.json"
    json_list_file.write_text(
        json.dumps(
            [
                {
                    "name": "cf_clearance",
                    "value": "list-cf-val",
                    "domain": ".exito.com",
                    "httpOnly": True,
                    "secure": True,
                    "expirationDate": future_ts,
                }
            ]
        ),
        encoding="utf-8",
    )
    fmt_list, meta_list = inspect_cookie_file(json_list_file, now=now)
    assert fmt_list == "json_list"
    assert meta_list[0].http_only is True
    loaded_list = load_cookie_file(json_list_file, now=now)
    assert loaded_list["cf_clearance"].reveal() == "list-cf-val"
    assert "list-cf-val" not in repr(loaded_list)

    json_dict_file = tmp_path / "cookies_dict.json"
    json_dict_file.write_text(
        json.dumps({"merchant_id": "exito", "cookies": {"sid": "dict-sid-val"}}),
        encoding="utf-8",
    )
    fmt_dict, _ = inspect_cookie_file(json_dict_file)
    assert fmt_dict == "json_dict"
    assert load_cookie_file(json_dict_file)["sid"].reveal() == "dict-sid-val"

    header_file = tmp_path / "cookies_header.txt"
    header_file.write_text(
        "Cookie: cf_clearance=hdr-cf-val; VtexIdclientAutCookie_exito=hdr-vtex==\n",
        encoding="utf-8",
    )
    fmt_hdr, meta_hdr = inspect_cookie_file(header_file)
    assert fmt_hdr == "cookie_header"
    assert [m.name for m in meta_hdr] == ["cf_clearance", "VtexIdclientAutCookie_exito"]
    loaded_hdr = load_cookie_file(header_file)
    assert loaded_hdr["cf_clearance"].reveal() == "hdr-cf-val"
    assert loaded_hdr["VtexIdclientAutCookie_exito"].reveal() == "hdr-vtex=="
    assert "hdr-cf-val" not in str(loaded_hdr)


def test_redact_text_scrubs_webhook_token_and_login_keys() -> None:
    raw = (
        "X-Grocery-Hub-Token: super-webhook-secret-99\n"
        '{"code_webhook_token": "tok-abc-123", "access_key_login": "owner@mail.co", '
        '"bearer_token": "jwt-xyz-999"}'
    )
    scrubbed = redact_text(raw)
    for sensitive in ("super-webhook-secret-99", "tok-abc-123", "owner@mail.co", "jwt-xyz-999"):
        assert sensitive not in scrubbed

