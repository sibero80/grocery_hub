"""Unit tests for pure-Python WhatsApp group discovery and HA bridge."""

from __future__ import annotations

import importlib
import json
from typing import Any

from custom_components.grocery_hub.core.secrets import RedactedSecret
from custom_components.grocery_hub.core.whatsapp_groups import (
    WhatsAppGroupDiscoveryClient,
    extract_phone_digits,
    is_group_jid,
    normalize_whatsapp_jid,
    parse_owner_numbers,
    parse_whatsapp_groups_payload,
)


def test_jid_normalization_and_owner_number_parsing() -> None:
    assert normalize_whatsapp_jid("573001112233") == "573001112233@s.whatsapp.net"
    assert normalize_whatsapp_jid("120363000111222@G.US") == "120363000111222@g.us"
    assert is_group_jid("120363000111222@g.us") is True
    assert is_group_jid("573001112233@s.whatsapp.net") is False
    assert extract_phone_digits("573001112233:12@s.whatsapp.net") == "573001112233"

    owners = parse_owner_numbers("573001112233, +57 300 111 2233\n573009998877@s.whatsapp.net")
    assert len(owners) == 2
    assert extract_phone_digits(owners[0]) == "573001112233"
    assert extract_phone_digits(owners[1]) == "573009998877"


def test_parse_whatsapp_groups_payload_filters_dedupes_and_sorts() -> None:
    payload = {
        "groups": [
            {"id": "573001112233@s.whatsapp.net", "subject": "Direct Chat"},
            {"id": "120363999@g.us", "subject": "120363999@g.us"},
            {"id": "120363999@g.us", "subject": "Mercado", "participantsCount": 2},
            {"jid": "120363111@g.us", "name": "Familia", "participants": ["a", "b", "c"]},
        ]
    }
    groups = parse_whatsapp_groups_payload(payload, account="573125206457")
    assert [g.name for g in groups] == ["Familia", "Mercado"]
    assert groups[0].participants_count == 3
    assert groups[1].jid == "120363999@g.us"
    assert groups[1].participants_count == 2
    assert groups[1].account == "573125206457"


async def test_discovery_client_fetches_groups_and_falls_back_to_chats() -> None:
    class _Resp:
        def __init__(self, status: int, body: Any) -> None:
            self.status = status
            self._body = json.dumps(body)

        async def __aenter__(self) -> _Resp:
            return self

        async def __aexit__(self, *args: object) -> None:
            return None

        async def text(self) -> str:
            return self._body

    class _FakeSession:
        def __init__(self, responses: dict[str, tuple[int, Any]]) -> None:
            self.calls: list[tuple[str, dict[str, str], dict[str, str]]] = []
            self._responses = responses

        def get(
            self,
            url: str,
            *,
            headers: dict[str, str],
            params: dict[str, str],
            timeout: Any,
        ) -> _Resp:
            del timeout
            self.calls.append((url, headers, params))
            for suffix, pair in self._responses.items():
                if url.endswith(suffix):
                    return _Resp(*pair)
            return _Resp(404, {})

    session = _FakeSession(
        {
            "/groups": (404, {}),
            "/chats": (
                200,
                [
                    {"jid": "120363555@g.us", "name": "Mercado", "participantsCount": 2},
                    {"jid": "573001112233@s.whatsapp.net", "name": "Owner"},
                ],
            ),
        }
    )
    client = WhatsAppGroupDiscoveryClient(session=session)  # type: ignore[arg-type]
    groups = await client.fetch_groups(
        "http://localhost:8066",
        api_key=RedactedSecret("wa-secret"),
        session_id="default",
        account="573125206457",
    )
    assert len(groups) == 1
    assert groups[0].name == "Mercado"
    assert session.calls[0][1]["X-Auth-Token"] == "wa-secret"
    assert session.calls[0][0].endswith("/groups")
    assert session.calls[1][0].endswith("/chats")


async def test_ha_whatsapp_bridge_discovery_and_send_schema() -> None:
    bridge = importlib.import_module("custom_components.grocery_hub.whatsapp_bridge")

    class _FakeServices:
        def __init__(self) -> None:
            self._registered: set[tuple[str, str]] = set()

        def register(self, domain: str, service: str) -> None:
            self._registered.add((domain, service))

        def has_service(self, domain: str, service: str) -> bool:
            return (domain, service) in self._registered

    class _FakeConfigEntries:
        def __init__(self, entries: list[Any]) -> None:
            self._entries = entries

        def async_entries(self, domain: str) -> list[Any]:
            return [e for e in self._entries if e.domain == domain]

    class _FakeRuntime:
        async def get_groups(self) -> list[dict[str, Any]]:
            return [{"id": "120363777@g.us", "subject": "Mercado", "participantsCount": 2}]

    wa_entry = type(
        "_WaEntry",
        (),
        {
            "entry_id": "wa-1",
            "domain": "whatsapp",
            "title": "WhatsApp (573125206457)",
            "data": {"url": "", "session_id": "default", "api_key": "wa-key"},
            "options": {},
            "runtime_data": _FakeRuntime(),
        },
    )()
    hass = type(
        "_FakeHass",
        (),
        {
            "config_entries": _FakeConfigEntries([wa_entry]),
            "services": _FakeServices(),
            "states": type("_States", (), {"async_entity_ids": lambda self: []})(),
        },
    )()

    accounts = await bridge.async_discover_whatsapp_accounts(hass)
    assert len(accounts) == 1
    assert accounts[0]["number"] == "573125206457"

    groups = await bridge.async_discover_whatsapp_groups(
        hass,
        account_number="573125206457",
    )
    assert [g.name for g in groups] == ["Mercado"]

    # v1 addon registers only send_message (no send_poll / send_buttons)
    hass.services.register("whatsapp", "send_message")
    assert await bridge.async_detect_whatsapp_send_schema(hass) == "addon_v1"

    # FaserF registers send_poll as well
    hass.services.register("whatsapp", "send_poll")
    assert await bridge.async_detect_whatsapp_send_schema(hass) == "faserf"
