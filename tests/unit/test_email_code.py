"""Unit tests for the owner-delegated n8n access-key handoff (ADR-005)."""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Any

import pytest
from custom_components.grocery_hub.core.email_code import (
    ENV_LOGIN,
    ENV_WEBHOOK_TOKEN,
    ENV_WEBHOOK_URL,
    MAX_SEEN_MESSAGE_IDS,
    N8nCodeProvider,
    provider_from_config,
    provider_from_env,
)
from custom_components.grocery_hub.core.errors import Unavailable
from custom_components.grocery_hub.core.secrets import RedactedSecret

pytestmark = pytest.mark.unit

_URL = "http://n8n.local:5678/webhook/grocery-hub-exito-access-key"
_SINCE = datetime(2026, 12, 2, 20, 30, tzinfo=UTC)

CapturedCall = tuple[str, dict[str, str], dict[str, Any]]


def _transport(
    status: int,
    body: dict[str, Any],
    calls: list[CapturedCall],
) -> Any:
    async def _call(
        url: str,
        headers: Any,
        payload: Any,
        timeout_s: float,
    ) -> tuple[int, dict[str, Any]]:
        del timeout_s
        calls.append((url, dict(headers), dict(payload)))
        return status, body

    return _call


async def test_fetch_code_posts_handoff_and_returns_key() -> None:
    calls: list[CapturedCall] = []
    provider = N8nCodeProvider(
        url=_URL,
        token=RedactedSecret("s3cret"),
        transport=_transport(200, {"status": "ok", "code": "284671"}, calls),
    )

    code = await provider.fetch_code(
        merchant_id="exito",
        login=" owner@example.com ",
        since=_SINCE,
        timeout_s=45,
    )

    assert code == "284671"
    url, headers, payload = calls[0]
    assert url == _URL
    assert headers["X-Grocery-Hub-Token"] == "s3cret"
    assert headers["Content-Type"] == "application/json"
    assert payload["merchant"] == "exito"
    assert payload["login"] == "owner@example.com"
    assert payload["since"] == "2026-12-02T20:30:00Z"
    assert payload["timeout_s"] == 45
    assert len(str(payload["request_id"])) == 16


async def test_fetch_code_returns_none_on_workflow_timeout() -> None:
    calls: list[CapturedCall] = []
    provider = N8nCodeProvider(
        url=_URL,
        transport=_transport(200, {"status": "timeout"}, calls),
    )

    assert (
        await provider.fetch_code(
            merchant_id="exito", login="owner@example.com", since=_SINCE
        )
        is None
    )


async def test_fetch_code_omits_header_without_token() -> None:
    calls: list[CapturedCall] = []
    provider = N8nCodeProvider(
        url=_URL,
        transport=_transport(200, {"status": "ok", "code": "1234"}, calls),
    )

    await provider.fetch_code(merchant_id="exito", login="owner@example.com", since=_SINCE)

    assert "X-Grocery-Hub-Token" not in calls[0][1]


@pytest.mark.parametrize(
    ("status", "body"),
    [
        (200, {"status": "ok", "code": "not-a-code"}),
        (200, {"status": "ok", "code": "123456789"}),
        (200, {"status": "ok"}),
        (401, {"message": "bad token"}),
        (500, {"message": "boom"}),
    ],
)
async def test_fetch_code_rejects_bad_handoff_replies(
    status: int, body: dict[str, Any]
) -> None:
    calls: list[CapturedCall] = []
    provider = N8nCodeProvider(url=_URL, transport=_transport(status, body, calls))

    with pytest.raises(Unavailable):
        await provider.fetch_code(merchant_id="exito", login="owner@example.com", since=_SINCE)


async def test_fetch_code_wraps_transport_failure() -> None:
    async def _boom(url: str, headers: Any, payload: Any, timeout_s: float) -> Any:
        del url, headers, payload, timeout_s
        raise OSError("network down")

    provider = N8nCodeProvider(url=_URL, transport=_boom)

    with pytest.raises(Unavailable, match="unreachable"):
        await provider.fetch_code(merchant_id="exito", login="owner@example.com", since=_SINCE)


def test_provider_from_env_is_opt_in(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (ENV_WEBHOOK_URL, ENV_WEBHOOK_TOKEN, ENV_LOGIN):
        monkeypatch.delenv(name, raising=False)

    assert provider_from_env() is None

    monkeypatch.setenv(ENV_WEBHOOK_URL, _URL)
    monkeypatch.setenv(ENV_WEBHOOK_TOKEN, "tok")
    provider = provider_from_env()

    assert provider is not None
    assert provider.url == _URL
    assert provider.token is not None
    assert provider.token.reveal() == "tok"


def test_provider_from_config_reads_secret_file() -> None:
    provider = provider_from_config(
        {
            "code_webhook_url": RedactedSecret(_URL),
            "code_webhook_token": RedactedSecret("tok"),
            "access_key_login": RedactedSecret("owner@example.com"),
        }
    )

    assert provider is not None
    assert provider.url == _URL
    assert provider.token is not None
    assert provider.token.reveal() == "tok"
    assert provider_from_config({}) is None
    assert provider_from_config({"code_webhook_url": RedactedSecret("nope")}) is None


def test_provider_rejects_non_http_url() -> None:
    with pytest.raises(ValueError, match="http"):
        N8nCodeProvider(url="ftp://n8n.local/webhook")


@pytest.mark.parametrize(
    ("status", "body", "detail"),
    [
        (401, {}, "access_key_webhook_auth"),
        (403, {"message": "bad token"}, "access_key_webhook_auth"),
        (500, {"message": "boom"}, "access_key_webhook_http"),
        (200, {"status": "error"}, "access_key_webhook_status"),
        (200, {}, "access_key_webhook_status"),
        (200, {"status": "ok", "code": ""}, "access_key_webhook_bad_code"),
    ],
)
async def test_fetch_code_reports_actionable_failure_details(
    status: int,
    body: dict[str, Any],
    detail: str,
) -> None:
    calls: list[CapturedCall] = []
    provider = N8nCodeProvider(
        url=_URL,
        token=RedactedSecret("rotate-me"),
        transport=_transport(status, body, calls),
    )

    with pytest.raises(Unavailable) as exc_info:
        await provider.fetch_code(merchant_id="exito", login="owner@example.com", since=_SINCE)

    assert exc_info.value.detail == detail
    assert "rotate-me" not in str(exc_info.value)


@pytest.mark.parametrize(
    "public_http_url",
    [
        "http://example.com/webhook",
        "http://8.8.8.8:5678/webhook",
        "http://n8n.example.org/webhook",
    ],
)
def test_provider_rejects_public_cleartext_http(public_http_url: str) -> None:
    with pytest.raises(ValueError, match="http"):
        N8nCodeProvider(url=public_http_url)


@pytest.mark.parametrize(
    "allowed_url",
    [
        "https://hooks.example.com/webhook",
        "http://127.0.0.1:5678/webhook",
        "http://localhost:5678/webhook",
        "http://[::1]:5678/webhook",
        "http://10.0.0.5:5678/webhook",
        "http://172.16.4.10:5678/webhook",
        "http://192.168.1.50:5678/webhook",
        "http://n8n.local:5678/webhook",
        "http://n8n.lan:5678/webhook",
        "http://n8n.home.arpa:5678/webhook",
        "http://n8n:5678/webhook",
    ],
)
def test_provider_allows_https_and_local_lan_http(allowed_url: str) -> None:
    provider = N8nCodeProvider(url=allowed_url, token=RedactedSecret("tok"))
    assert provider.url == allowed_url


def test_provider_warns_when_token_missing_on_non_loopback_host(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.WARNING):
        N8nCodeProvider(url="http://n8n.local:5678/webhook", token=None)
    assert any("without webhook token" in rec.message for rec in caplog.records)

    caplog.clear()
    with caplog.at_level(logging.WARNING):
        N8nCodeProvider(url="http://127.0.0.1:5678/webhook", token=None)
    assert not any("without webhook token" in rec.message for rec in caplog.records)


async def test_fetch_code_deduplicates_seen_message_ids() -> None:
    replies = [
        (200, {"status": "ok", "code": "284671", "source": {"message_id": "msg-1"}}),
        (200, {"status": "ok", "code": "284671", "source": {"message_id": "msg-1"}}),
        (200, {"status": "ok", "code": "931420", "source": {"message_id": "msg-2"}}),
    ]

    async def _transport_seq(
        url: str, headers: Any, payload: Any, timeout_s: float
    ) -> tuple[int, dict[str, Any]]:
        del url, headers, payload, timeout_s
        return replies.pop(0)

    provider = N8nCodeProvider(url=_URL, token=RedactedSecret("tok"), transport=_transport_seq)

    first = await provider.fetch_code(
        merchant_id="exito", login="owner@example.com", since=_SINCE
    )
    # A replay is a broken handoff, not "no mail yet": it must not be reported as
    # a quiet timeout, because the adapter counts those as INV-5 login failures.
    with pytest.raises(Unavailable) as stale:
        await provider.fetch_code(
            merchant_id="exito", login="owner@example.com", since=_SINCE
        )
    fresh = await provider.fetch_code(
        merchant_id="exito", login="owner@example.com", since=_SINCE
    )

    assert first == "284671"
    assert stale.value.detail == "access_key_webhook_stale"
    assert fresh == "931420"


async def test_seen_message_ids_are_bounded() -> None:
    """The consumed-mail cache must not grow for the lifetime of the instance."""

    async def _transport_seq(
        url: str, headers: Any, payload: Any, timeout_s: float
    ) -> tuple[int, dict[str, Any]]:
        del url, headers, timeout_s
        return 200, {
            "status": "ok",
            "code": "284671",
            "source": {"message_id": f"msg-{payload['request_id']}"},
        }

    provider = N8nCodeProvider(url=_URL, token=RedactedSecret("tok"), transport=_transport_seq)

    for _ in range(MAX_SEEN_MESSAGE_IDS + 25):
        assert await provider.fetch_code(
            merchant_id="exito", login="owner@example.com", since=_SINCE
        ) == "284671"

    assert len(provider._seen_message_ids) == MAX_SEEN_MESSAGE_IDS
    assert len(provider._seen_message_order) == MAX_SEEN_MESSAGE_IDS


async def test_seen_message_ids_export_restore_and_hook() -> None:
    hook_calls: list[list[str]] = []

    async def _transport_ok(
        url: str, headers: Any, payload: Any, timeout_s: float
    ) -> tuple[int, dict[str, Any]]:
        del url, headers, payload, timeout_s
        return 200, {"status": "ok", "code": "654321", "source": {"message_id": "msg-fresh"}}

    provider = N8nCodeProvider(url=_URL, token=RedactedSecret("tok"), transport=_transport_ok)
    object.__setattr__(
        provider,
        "on_seen_change",
        lambda: hook_calls.append(provider.export_seen_message_ids()),
    )
    provider.restore_seen_message_ids(["msg-old-1", "msg-old-2", 123, "  "])
    assert provider.export_seen_message_ids() == ["msg-old-1", "msg-old-2"]
    assert hook_calls == []

    assert (
        await provider.fetch_code(
            merchant_id="exito", login="owner@example.com", since=_SINCE
        )
        == "654321"
    )
    assert hook_calls == [["msg-old-1", "msg-old-2", "msg-fresh"]]

    # Replaying an ID restored from a prior session still raises stale rather than None.
    async def _transport_replay(
        url: str, headers: Any, payload: Any, timeout_s: float
    ) -> tuple[int, dict[str, Any]]:
        del url, headers, payload, timeout_s
        return 200, {"status": "ok", "code": "111111", "source": {"message_id": "msg-old-1"}}

    restarted = N8nCodeProvider(
        url=_URL, token=RedactedSecret("tok"), transport=_transport_replay
    )
    restarted.restore_seen_message_ids(provider.export_seen_message_ids())
    with pytest.raises(Unavailable) as exc_info:
        await restarted.fetch_code(
            merchant_id="exito", login="owner@example.com", since=_SINCE
        )
    assert exc_info.value.detail == "access_key_webhook_stale"
