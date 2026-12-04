"""Unit tests for core/dialog_channels.py (§12.1-§12.2, WP-WA0, INV-3, NFR-3)."""

from __future__ import annotations

import asyncio
import logging
import threading
from collections import defaultdict
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

import pytest

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping
from custom_components.grocery_hub.core.dialog import UserDialogChannel
from custom_components.grocery_hub.core.dialog_channels import (
    NEW_WHATSAPP_MESSAGE_EVENT,
    WHATSAPP_BUTTON_PRESSED_EVENT,
    WHATSAPP_MESSAGE_RECEIVED_EVENT,
    EventSubscriber,
    FallbackDialogChannel,
    HaNotifyChannel,
    IncomingWhatsAppMessage,
    ServiceCaller,
    WhatsAppOwnerChannel,
    parse_choice_reply,
)
from custom_components.grocery_hub.core.models import Option
from custom_components.grocery_hub.core.secrets import RedactedSecret
from custom_components.grocery_hub.core.whatsapp_groups import parse_group_owner_lids

pytestmark = pytest.mark.unit


@dataclass
class FakeServiceCaller:
    calls: list[tuple[str, str, dict[str, Any]]] = field(default_factory=list)
    fail_services: set[str] = field(default_factory=set)
    message_seq: int = 0

    async def async_call(
        self,
        domain: str,
        service: str,
        service_data: Mapping[str, Any] | None = None,
        *,
        blocking: bool = True,
        return_response: bool = False,
    ) -> Mapping[str, Any] | None:
        full_name = f"{domain}.{service}"
        payload = dict(service_data or {})
        self.calls.append((domain, service, payload))
        if full_name in self.fail_services:
            raise RuntimeError(f"Service {full_name} unavailable for {payload.get('target')}")
        self.message_seq += 1
        msg_id = f"wamid-{self.message_seq}"
        if return_response:
            return {"success": True, "message_id": msg_id, "message_ids": [msg_id], "errors": []}
        return None


class FakeEventBus:
    def __init__(self) -> None:
        self._listeners: dict[str, list[Callable[[Any], Any]]] = defaultdict(list)

    def async_listen(
        self,
        event_type: str,
        listener: Callable[[Any], Any],
    ) -> Callable[[], None]:
        self._listeners[event_type].append(listener)

        def _unsub() -> None:
            if listener in self._listeners[event_type]:
                self._listeners[event_type].remove(listener)

        return _unsub

    def fire(self, event_type: str, data: Mapping[str, Any]) -> None:
        for listener in list(self._listeners.get(event_type, [])):
            listener(data)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("1", "leave"),
        ("2", "include"),
        ("3", "replace"),
        ("Opción 2", "include"),
        ("dejar", "leave"),
        ("incluir", "include"),
        ("reemplazar", "replace"),
        ("1. Dejar carrito", "leave"),
    ],
)
def test_spanish_choice_reply_parser_cart_policy(raw: str, expected: str) -> None:
    options = [
        Option(id="leave", label="Dejar carrito"),
        Option(id="include", label="Incluir carrito"),
        Option(id="replace", label="Reemplazar carrito"),
    ]
    assert parse_choice_reply(raw, options) == expected


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("sí", "approve"),
        ("si", "approve"),
        ("aprobar", "approve"),
        ("no", "cancel"),
        ("cancelar", "cancel"),
    ],
)
def test_spanish_choice_reply_parser_approval(raw: str, expected: str) -> None:
    options = [
        Option(id="approve", label="Aprobar plan"),
        Option(id="cancel", label="Cancelar"),
    ]
    assert parse_choice_reply(raw, options) == expected


async def test_whatsapp_buttons_as_polls_and_button_pressed_event() -> None:
    services = FakeServiceCaller()
    bus = FakeEventBus()
    assert isinstance(services, ServiceCaller)
    assert isinstance(bus, EventSubscriber)

    channel = WhatsAppOwnerChannel(
        services,
        bus,
        owner_target="573001112233@s.whatsapp.net",
        buttons_as_polls=True,
    )
    assert isinstance(channel, UserDialogChannel)

    options = [
        Option(id="leave", label="Dejar"),
        Option(id="include", label="Incluir"),
        Option(id="replace", label="Reemplazar"),
    ]

    task = asyncio.create_task(
        channel.ask_choice("cart:q1", "¿Qué hacemos con el carrito?", options, 10, "leave")
    )
    await asyncio.sleep(0)

    assert len(services.calls) == 1
    domain, service, data = services.calls[0]
    assert (domain, service) == ("whatsapp", "send_buttons")
    assert data["buttons"] == [
        {"id": "leave", "displayText": "Dejar"},
        {"id": "include", "displayText": "Incluir"},
        {"id": "replace", "displayText": "Reemplazar"},
    ]

    # Unauthorized stranger event must be ignored
    bus.fire(
        WHATSAPP_BUTTON_PRESSED_EVENT,
        {"sender_number": "573999999999", "button_id": "replace"},
    )
    await asyncio.sleep(0)
    assert not task.done()

    # Owner presses button
    bus.fire(
        WHATSAPP_BUTTON_PRESSED_EVENT,
        {"sender_number": "573001112233", "button_id": "include"},
    )
    answer = await task
    assert answer.value == "include"
    assert answer.timed_out is False
    assert answer.channel == "whatsapp"
    channel.close()


async def test_whatsapp_poll_for_4_to_12_options_and_spanish_text_reply() -> None:
    services = FakeServiceCaller()
    bus = FakeEventBus()
    channel = WhatsAppOwnerChannel(
        services, bus, owner_target="573001112233", buttons_as_polls=True
    )

    options = [
        Option(id="sku_1", label="Leche Alquería 1L"),
        Option(id="sku_2", label="Leche Colanta 1L"),
        Option(id="sku_3", label="Leche Alpina 1L"),
        Option(id="skip", label="Omitir producto"),
    ]

    task = asyncio.create_task(
        channel.ask_choice("match:milk", "Elige leche:", options, 10, None)
    )
    await asyncio.sleep(0)

    assert len(services.calls) == 1
    domain, service, data = services.calls[0]
    assert (domain, service) == ("whatsapp", "send_poll")
    assert data["allow_multiple_responses"] is False
    assert len(data["options"]) == 4

    # Simulate incoming Spanish numeric reply via whatsapp_message_received
    bus.fire(
        WHATSAPP_MESSAGE_RECEIVED_EVENT,
        {
            "type": "message",
            "sender_number": "573001112233",
            "text": "2",
        },
    )
    ans = await task
    assert ans.value == "sku_2"
    assert ans.timed_out is False
    channel.close()


async def test_whatsapp_send_message_fallback_and_idempotency_and_timeout() -> None:
    services = FakeServiceCaller(fail_services={"whatsapp.send_buttons", "whatsapp.send_poll"})
    bus = FakeEventBus()
    channel = WhatsAppOwnerChannel(
        services, bus, owner_target="573001112233", buttons_as_polls=True
    )

    options = [
        Option(id="approve", label="Aprobar"),
        Option(id="cancel", label="Cancelar"),
    ]

    # Concurrent duplicate asks for the same question_id must send only once
    t1 = asyncio.create_task(channel.ask_choice("plan:1", "¿Aprobar?", options, 10, "cancel"))
    t2 = asyncio.create_task(channel.ask_choice("plan:1", "¿Aprobar?", options, 10, "cancel"))
    await asyncio.sleep(0)

    # send_buttons failed -> send_poll failed -> send_message succeeded (1 actual fallback send)
    assert services.calls[-1][:2] == ("whatsapp", "send_message")
    send_message_calls = [c for c in services.calls if c[:2] == ("whatsapp", "send_message")]
    assert len(send_message_calls) == 1

    bus.fire(
        WHATSAPP_MESSAGE_RECEIVED_EVENT,
        {"sender_number": "573001112233", "raw": {"message": {"conversation": "sí"}}},
    )
    a1, a2 = await asyncio.gather(t1, t2)
    assert a1 == a2
    assert a1.value == "approve"

    # Sequential duplicate ask returns cached answer without calling services again
    prev_call_count = len(services.calls)
    a3 = await channel.ask_choice("plan:1", "¿Aprobar?", options, 10, "cancel")
    assert a3 == a1
    assert len(services.calls) == prev_call_count

    # Timeout falls back to stated default
    timed_out_ans = await channel.ask_choice(
        "cart:timeout",
        "Carrito existente",
        [Option(id="leave", label="Dejar"), Option(id="replace", label="Reemplazar")],
        timeout_s=0,
        default="leave",
    )
    assert timed_out_ans.timed_out is True
    assert timed_out_ans.value == "leave"
    channel.close()


async def test_ha_notify_channel_and_fallback_and_inv3_redaction(
    caplog: pytest.LogCaptureFixture,
) -> None:
    secret_phone = "573009876543"
    secret_jid = f"{secret_phone}@s.whatsapp.net"
    services = FakeServiceCaller(fail_services={"whatsapp.send_message", "whatsapp.send_buttons"})
    bus = FakeEventBus()

    test_logger = logging.getLogger("test.dialog_channels.redaction")
    test_logger.setLevel(logging.DEBUG)

    wa = WhatsAppOwnerChannel(
        services,
        bus,
        owner_target=RedactedSecret(secret_jid),
        account=RedactedSecret("acct_secret_99"),
        logger=test_logger,
    )
    # INV-3: repr never exposes phone/JID/account
    assert secret_phone not in repr(wa)
    assert "acct_secret_99" not in repr(wa)

    ha = HaNotifyChannel(
        services,
        event_subscriber=bus,
        mobile_notify_service="notify.mobile_app_owner",
    )
    fallback_channel = FallbackDialogChannel(wa, ha, logger=test_logger)

    with caplog.at_level(logging.DEBUG, logger="test.dialog_channels.redaction"):
        # Primary notify fails (raises mentioning target) -> falls back to HA persistent + mobile
        await fallback_channel.notify("Precio bajó", level="info")
        assert ("persistent_notification", "create") in [(d, s) for d, s, _ in services.calls]
        assert ("notify", "mobile_app_owner") in [(d, s) for d, s, _ in services.calls]

        # ask_choice via HA actionable notification
        options = [Option(id="leave", label="Leave"), Option(id="include", label="Include")]
        task = asyncio.create_task(
            ha.ask_choice("ha:q1", "Choose policy", options, timeout_s=10, default="leave")
        )
        await asyncio.sleep(0)
        bus.fire("mobile_app_notification_action", {"action": "grocery_hub:ha:q1:include"})
        ans = await task
        assert ans.value == "include"
        assert ans.channel == "ha_notify"

        # ask_text via HA reply event
        text_task = asyncio.create_task(ha.ask_text("ha:txt1", "Send item", timeout_s=10))
        await asyncio.sleep(0)
        bus.fire("grocery_hub_dialog_reply", {"question_id": "ha:txt1", "reply": "2 leche 1L"})
        text_ans = await text_task
        assert text_ans.value == "2 leche 1L"
        assert text_ans.timed_out is False

    # INV-3: phone/JID/account never appear in logs
    assert secret_phone not in caplog.text
    assert secret_jid not in caplog.text
    assert "acct_secret_99" not in caplog.text
    wa.close()


async def test_whatsapp_colon_option_ids_and_poll_vote_correlation() -> None:
    services = FakeServiceCaller()
    bus = FakeEventBus()
    channel = WhatsAppOwnerChannel(
        services, bus, owner_target="573001112233", buttons_as_polls=True
    )

    options = [
        Option(id="euro:1", label="Leche Euro 1L"),
        Option(id="exito:2", label="Leche Éxito 1L"),
    ]
    task1 = asyncio.create_task(
        channel.ask_choice("sku_map:10:d1", "Elige SKU:", options, 10, None)
    )
    await asyncio.sleep(0)
    # button_id with colon in Option.id ("exito:2") must NOT split on ':' to "2"
    bus.fire(
        WHATSAPP_BUTTON_PRESSED_EVENT,
        {"sender_number": "573001112233", "button_id": "exito:2"},
    )
    ans1 = await task1
    assert ans1.value == "exito:2"

    # Poll vote list correlation with pollCreationMessageKey.id
    poll_opts = [
        Option(id="exito:1", label="Leche Alquería 1L"),
        Option(id="euro:2", label="Leche Colanta 1L"),
        Option(id="d1:3", label="Leche D1 1L"),
        Option(id="skip", label="Omitir"),
    ]
    task2 = asyncio.create_task(
        channel.ask_choice("sku_map:20:d2", "Elige marca:", poll_opts, 10, None)
    )
    await asyncio.sleep(0)
    sent_wamid = f"wamid-{services.message_seq}"
    bus.fire(
        WHATSAPP_MESSAGE_RECEIVED_EVENT,
        {
            "sender_number": "573001112233",
            "vote": ["2. Leche Colanta 1L"],
            "raw": {
                "message": {
                    "pollUpdateMessage": {
                        "pollCreationMessageKey": {"id": sent_wamid},
                    }
                }
            },
        },
    )
    ans2 = await task2
    assert ans2.value == "euro:2"
    channel.close()


async def test_concurrent_inflight_callers_propagate_send_failure() -> None:
    class _SlowFailServices:
        async def async_call(
            self,
            domain: str,
            service: str,
            service_data: Mapping[str, Any] | None = None,
            *,
            blocking: bool = True,
            return_response: bool = False,
        ) -> Mapping[str, Any] | None:
            await asyncio.sleep(0.01)
            raise RuntimeError("boom")

    bus = FakeEventBus()
    slow_services = _SlowFailServices()

    wa = WhatsAppOwnerChannel(slow_services, bus, owner_target="573001112233")
    t1 = asyncio.create_task(
        wa.ask_choice(
            "fail:wa",
            "Choose",
            [Option(id="a", label="A"), Option(id="b", label="B")],
            timeout_s=5,
            default="a",
        )
    )
    t2 = asyncio.create_task(
        wa.ask_choice(
            "fail:wa",
            "Choose",
            [Option(id="a", label="A"), Option(id="b", label="B")],
            timeout_s=5,
            default="a",
        )
    )
    res_wa = await asyncio.wait_for(
        asyncio.gather(t1, t2, return_exceptions=True),
        timeout=1.0,
    )
    assert all(isinstance(r, RuntimeError) for r in res_wa)
    wa.close()

    ha = HaNotifyChannel(slow_services, event_subscriber=bus)
    h1 = asyncio.create_task(ha.ask_text("fail:ha", "Enter", timeout_s=5))
    h2 = asyncio.create_task(ha.ask_text("fail:ha", "Enter", timeout_s=5))
    res_ha = await asyncio.wait_for(
        asyncio.gather(h1, h2, return_exceptions=True),
        timeout=1.0,
    )
    assert all(isinstance(r, RuntimeError) for r in res_ha)


async def test_whatsapp_group_scoping_approval_rules_and_ingest() -> None:
    bus = FakeEventBus()
    services = FakeServiceCaller()
    ingested: list[IncomingWhatsAppMessage] = []

    async def _on_ingest(msg: IncomingWhatsAppMessage) -> None:
        ingested.append(msg)

    channel = WhatsAppOwnerChannel(
        services,
        bus,
        owner_target="120363999888@g.us",
        account="573125206457",
        authorized_owner_numbers=("573001112233",),
        approval_mode="owner_only",
        on_incoming_message=_on_ingest,
    )
    assert channel.is_group_target is True
    channel.start_listening()

    # 1. Messages from other groups or DMs must be ignored completely
    bus.fire(
        NEW_WHATSAPP_MESSAGE_EVENT,
        {
            "key": {
                "remoteJid": "120363000000@g.us",
                "fromMe": False,
                "id": "OTHER-1",
                "participantAlt": "573001112233@s.whatsapp.net",
            },
            "message": {"conversation": "1 leche"},
        },
    )
    await asyncio.sleep(0)
    assert ingested == []

    # 2. Group shopping list message triggers ingest + dedupes identical message ID
    payload = {
        "key": {
            "remoteJid": "120363999888@g.us",
            "fromMe": False,
            "id": "MSG-MERCADO-1",
            "participant": "111222@lid",
            "participantAlt": "573004445566@s.whatsapp.net",
        },
        "pushName": "Household Member",
        "message": {"conversation": "Huevos, mango, tomate"},
    }
    bus.fire(NEW_WHATSAPP_MESSAGE_EVENT, payload)
    bus.fire(
        WHATSAPP_MESSAGE_RECEIVED_EVENT,
        {
            "id": "MSG-MERCADO-1",
            "from": "120363999888@g.us",
            "sender": "573004445566@s.whatsapp.net",
            "content": "Huevos, mango, tomate",
            "is_group": True,
        },
    )
    await asyncio.sleep(0.02)
    assert len(ingested) == 1
    assert ingested[0].text == "Huevos, mango, tomate"
    assert ingested[0].is_group is True

    # 3. Non-owner member CAN confirm sku_map questions in group
    sku_task = asyncio.create_task(
        channel.ask_choice(
            "sku_map:4:exito",
            "Confirmar SKU?",
            [Option(id="123", label="Huevos Kikes"), Option(id="__none__", label="Otro")],
            timeout_s=5,
            default="__none__",
        )
    )
    await asyncio.sleep(0)
    bus.fire(
        NEW_WHATSAPP_MESSAGE_EVENT,
        {
            "key": {
                "remoteJid": "120363999888@g.us",
                "fromMe": False,
                "id": "MSG-SKU-1",
                "participantAlt": "573004445566@s.whatsapp.net",
            },
            "message": {"conversation": "1"},
        },
    )
    sku_ans = await sku_task
    assert sku_ans.value == "123"
    # Answer reply was consumed and not fed back into ingest
    await asyncio.sleep(0.01)
    assert len(ingested) == 1

    # 4. Plan approval requires authorized owner when approval_mode='owner_only'
    approval_task = asyncio.create_task(
        channel.ask_choice(
            "plan_approval:q-1:deadbeef",
            "Aprobar plan?",
            [Option(id="approve", label="Aprobar"), Option(id="cancel", label="Cancelar")],
            timeout_s=5,
            default="cancel",
        )
    )
    await asyncio.sleep(0)
    bus.fire(
        WHATSAPP_MESSAGE_RECEIVED_EVENT,
        {
            "id": "MSG-NONOWNER-APPROVE",
            "from": "120363999888@g.us",
            "sender_number": "573004445566",
            "content": "aprobar",
            "is_group": True,
        },
    )
    await asyncio.sleep(0.01)
    assert not approval_task.done()

    bus.fire(
        NEW_WHATSAPP_MESSAGE_EVENT,
        {
            "key": {
                "remoteJid": "120363999888@g.us",
                "fromMe": False,
                "id": "MSG-OWNER-APPROVE",
                "participantAlt": "573001112233@s.whatsapp.net",
            },
            "message": {"conversation": "aprobar"},
        },
    )
    approval_ans = await approval_task
    assert approval_ans.value == "approve"
    channel.close()


async def test_whatsapp_addon_v1_send_schema_payload() -> None:
    bus = FakeEventBus()
    services = FakeServiceCaller()
    channel = WhatsAppOwnerChannel(
        services,
        bus,
        owner_target="120363999888@g.us",
        account="573125206457",
        send_schema="addon_v1",
    )
    await channel.notify("Cotizando lista", level="info")
    domain, service, payload = services.calls[-1]
    assert (domain, service) == ("whatsapp", "send_message")
    assert payload == {
        "clientId": "573125206457@s.whatsapp.net",
        "to": "120363999888@g.us",
        "body": {"text": "[INFO] Cotizando lista"},
    }
    channel.close()


@pytest.mark.asyncio
async def test_whatsapp_captures_client_id_for_addon_v1_and_redaction() -> None:
    services = FakeServiceCaller()
    bus = FakeEventBus()
    ingested: list[IncomingWhatsAppMessage] = []
    channel = WhatsAppOwnerChannel(
        services,
        bus,
        owner_target=RedactedSecret("120363999000@g.us"),
        account=None,
        send_schema="addon_v1",
        on_incoming_message=ingested.append,
    )
    channel.start_listening()
    bus.fire(
        NEW_WHATSAPP_MESSAGE_EVENT,
        {
            "clientId": "573125206457@s.whatsapp.net",
            "key": {
                "remoteJid": "120363999000@g.us",
                "fromMe": False,
                "id": "WA-CID-1",
                "participant": "111222333@lid",
            },
            "message": {"conversation": "huevos"},
        },
    )
    await channel.notify("Buscando...", level="info")

    assert len(ingested) == 1
    assert services.calls[-1][2]["clientId"] == "573125206457@s.whatsapp.net"
    assert services.calls[-1][2]["to"] == "120363999000@g.us"
    assert services.calls[-1][2]["body"] == {"text": "[INFO] Buscando..."}
    assert "573125206457@s.whatsapp.net" not in channel._redact(
        "client 573125206457@s.whatsapp.net"
    )
    channel.close()


@pytest.mark.asyncio
async def test_whatsapp_lid_unauth_reply_sends_one_time_warning() -> None:
    services = FakeServiceCaller()
    bus = FakeEventBus()
    channel = WhatsAppOwnerChannel(
        services,
        bus,
        owner_target="120363999000@g.us",
        account="573125206457",
        authorized_owner_numbers=("573001112233",),
        approval_mode="owner_only",
        send_schema="addon_v1",
    )

    async def _reply_sequence() -> None:
        await asyncio.sleep(0.02)
        # Casual chat should NOT trigger auth warning
        bus.fire(
            NEW_WHATSAPP_MESSAGE_EVENT,
            {
                "key": {
                    "remoteJid": "120363999000@g.us",
                    "fromMe": False,
                    "id": "WA-CHAT-1",
                    "participant": "999888777@lid",
                },
                "message": {"conversation": "qué más pues"},
            },
        )
        await asyncio.sleep(0.02)
        assert not any("@lid" in str(call[2].get("body", "")) for call in services.calls)

        # Approval attempt from @lid triggers one-time warning
        for idx in range(2):
            bus.fire(
                NEW_WHATSAPP_MESSAGE_EVENT,
                {
                    "key": {
                        "remoteJid": "120363999000@g.us",
                        "fromMe": False,
                        "id": f"WA-LID-APPROVE-{idx}",
                        "participant": "999888777@lid",
                    },
                    "message": {"conversation": "aprobar"},
                },
            )
            await asyncio.sleep(0.02)

        # Authorized owner approves
        bus.fire(
            NEW_WHATSAPP_MESSAGE_EVENT,
            {
                "key": {
                    "remoteJid": "120363999000@g.us",
                    "fromMe": False,
                    "id": "WA-OWNER-OK",
                    "participantAlt": "573001112233@s.whatsapp.net",
                },
                "message": {"conversation": "1"},
            },
        )

    driver = asyncio.create_task(_reply_sequence())
    ans = await channel.ask_choice(
        "plan_approval:q-lid:hash12",
        "¿Aprobar plan?",
        [Option(id="approve", label="Aprobar"), Option(id="reject", label="Rechazar")],
        timeout_s=5,
        default="reject",
    )
    await driver

    assert ans.value == "approve"
    lid_warnings = [
        call[2]["body"]["text"]
        for call in services.calls
        if isinstance(call[2].get("body"), dict)
        and "@lid" in str(call[2]["body"].get("text", ""))
    ]
    assert len(lid_warnings) == 1
    assert "999888777" not in lid_warnings[0]
    assert "573001112233" not in lid_warnings[0]
    channel.close()


@pytest.mark.asyncio
async def test_resolve_future_threadsafe_from_worker_thread() -> None:
    services = FakeServiceCaller()
    bus = FakeEventBus()
    channel = WhatsAppOwnerChannel(
        services,
        bus,
        owner_target="573001112233",
        send_schema="addon_v1",
    )

    def _send_from_thread() -> None:
        bus.fire(
            NEW_WHATSAPP_MESSAGE_EVENT,
            {
                "key": {
                    "remoteJid": "573001112233@s.whatsapp.net",
                    "fromMe": False,
                    "id": "WA-THREAD-1",
                },
                "message": {"conversation": "1"},
            },
        )

    async def _trigger() -> None:
        await asyncio.sleep(0.02)
        t = threading.Thread(target=_send_from_thread)
        t.start()
        t.join(timeout=2)

    driver = asyncio.create_task(_trigger())
    ans = await channel.ask_choice(
        "plan_approval:q-thread:abc",
        "¿Aprobar?",
        [Option(id="approve", label="Aprobar"), Option(id="reject", label="Rechazar")],
        timeout_s=5,
        default="reject",
    )
    await driver
    assert ans.value == "approve"
    channel.close()


def test_parse_group_owner_lids_extracts_superadmin_and_owner_only() -> None:
    payload = {
        "id": "120363999000@g.us",
        "owner": "111222333444@lid",
        "participants": [
            {"id": "555666777888@lid", "username": "bot", "admin": None},
            {"id": "111222333444@lid", "username": "owner", "admin": "superadmin"},
            {"id": "999000111222@lid", "username": "member", "admin": None},
        ],
    }
    assert parse_group_owner_lids(payload) == ["111222333444@lid"]


@pytest.mark.asyncio
async def test_group_owner_only_accepts_resolved_owner_lid_and_redacts_it() -> None:
    services = FakeServiceCaller()
    bus = FakeEventBus()
    channel = WhatsAppOwnerChannel(
        services,
        bus,
        owner_target="120363999000@g.us",
        authorized_owner_numbers=["573001112233"],
        approval_mode="owner_only",
        send_schema="addon_v1",
    )
    channel.set_authorized_owner_lids([RedactedSecret("111222333444@lid")])
    assert any(s.reveal() == "111222333444@lid" for s in channel.redaction_secrets())

    async def _reply_sequence() -> None:
        await asyncio.sleep(0.02)
        # Non-owner @lid is still rejected
        bus.fire(
            NEW_WHATSAPP_MESSAGE_EVENT,
            {
                "key": {
                    "remoteJid": "120363999000@g.us",
                    "fromMe": False,
                    "id": "WA-NON-OWNER-LID",
                    "participant": "999000111222@lid",
                },
                "message": {"conversation": "1"},
            },
        )
        await asyncio.sleep(0.02)
        # Resolved owner/superadmin @lid IS accepted in owner_only mode
        bus.fire(
            NEW_WHATSAPP_MESSAGE_EVENT,
            {
                "key": {
                    "remoteJid": "120363999000@g.us",
                    "fromMe": False,
                    "id": "WA-OWNER-LID",
                    "participant": "111222333444@lid",
                },
                "message": {"conversation": "1"},
            },
        )

    driver = asyncio.create_task(_reply_sequence())
    ans = await channel.ask_choice(
        "plan_approval:q-lid-ok:abc",
        "¿Aprobar?",
        [Option(id="approve", label="Aprobar"), Option(id="reject", label="Rechazar")],
        timeout_s=5,
        default="reject",
    )
    await driver
    assert ans.value == "approve"
    channel.close()


@pytest.mark.asyncio
async def test_whatsapp_default_uses_numbered_plain_text_not_polls_or_buttons() -> None:
    services = FakeServiceCaller()
    bus = FakeEventBus()
    channel = WhatsAppOwnerChannel(
        services,
        bus,
        owner_target="573001112233",
        send_schema="faserf",
    )

    options = [
        Option(id="opt_1", label="Opción 1 ($1.000)"),
        Option(id="opt_2", label="Opción 2 ($2.000)"),
        Option(id="opt_3", label="Opción 3 ($3.000)"),
        Option(id="opt_4", label="Opción 4 ($4.000)"),
    ]
    task = asyncio.create_task(
        channel.ask_choice("match:plain", "Confirmar producto:", options, 10, None)
    )
    await asyncio.sleep(0)

    assert len(services.calls) == 1
    domain, service, data = services.calls[0]
    assert (domain, service) == ("whatsapp", "send_message")
    assert "send_poll" not in [s for _, s, _ in services.calls]
    assert "send_buttons" not in [s for _, s, _ in services.calls]
    assert "1. Opción 1" in data["message"]
    assert "Responde con el número (1, 2, ...)." in data["message"]

    bus.fire(
        WHATSAPP_MESSAGE_RECEIVED_EVENT,
        {"type": "message", "sender_number": "573001112233", "text": "2"},
    )
    ans = await task
    assert ans.value == "opt_2"
    assert ans.timed_out is False
    channel.close()

