"""Phase 1 owner dialog channel implementations (HA notify + WhatsApp) (§12.1-§12.2, NFR-3)."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import unicodedata
from collections import deque
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Final, Literal, Protocol, runtime_checkable

from .dialog import DialogLevel, UserDialogChannel
from .models import Answer, Option
from .secrets import REDACTED_PLACEHOLDER, RedactedSecret, RedactingLogFilter, redact_text
from .whatsapp_groups import (
    extract_phone_digits,
    is_group_jid,
    normalize_whatsapp_jid,
)

if TYPE_CHECKING:
    from .llm_assistant import LocalLlmAssistant

_LOGGER = logging.getLogger(__name__)
if not any(isinstance(f, RedactingLogFilter) for f in _LOGGER.filters):
    _LOGGER.addFilter(RedactingLogFilter())

DEFAULT_ACTION_EVENT: Final[str] = "mobile_app_notification_action"
DEFAULT_DIALOG_REPLY_EVENT: Final[str] = "grocery_hub_dialog_reply"
WHATSAPP_MESSAGE_RECEIVED_EVENT: Final[str] = "whatsapp_message_received"
NEW_WHATSAPP_MESSAGE_EVENT: Final[str] = "new_whatsapp_message"
WHATSAPP_BUTTON_PRESSED_EVENT: Final[str] = "whatsapp_button_pressed"
OWNER_ONLY_QUESTION_PREFIXES: Final[tuple[str, ...]] = (
    "plan_approval:",
    "cart_policy:",
    "cart_replace_confirm:",
    "grocy_ensure_userfields:",
)

type WhatsAppApprovalMode = Literal["owner_only", "any_group_member"]
type WhatsAppSendSchema = Literal["faserf", "addon_v1"]


@dataclass(frozen=True, slots=True)
class IncomingWhatsAppMessage:
    """Normalized incoming WhatsApp chat/group message ready for shopping ingest."""

    message_id: str | None
    chat_jid: str
    sender_id: str
    sender_name: str | None
    text: str
    is_group: bool
    received_at: datetime

_LEADING_NUM_RE: Final[re.Pattern[str]] = re.compile(
    r"^(?:opc?i[oó]n\s+|#)?(\d{1,2})(?:[.)\-:\s]+(.*))?$",
    re.IGNORECASE,
)

_AFFIRMATIVE_TOKENS: Final[frozenset[str]] = frozenset(
    {
        "si",
        "yes",
        "ok",
        "okay",
        "vale",
        "listo",
        "dale",
        "claro",
        "aprobar",
        "apruebo",
        "approve",
        "approved",
        "confirmar",
        "confirmo",
        "confirm",
        "aceptar",
        "acepto",
        "accept",
    }
)
_NEGATIVE_TOKENS: Final[frozenset[str]] = frozenset(
    {
        "no",
        "cancelar",
        "cancelo",
        "cancel",
        "rechazar",
        "rechazo",
        "reject",
        "decline",
        "abortar",
        "aborto",
        "abort",
    }
)
_POLICY_SYNONYMS: Final[dict[str, tuple[str, ...]]] = {
    "leave": ("dejar", "mantener", "conservar", "leave", "keep"),
    "include": ("incluir", "sumar", "agregar", "include", "add"),
    "replace": ("reemplazar", "vaciar", "cambiar", "replace", "overwrite"),
    "approve": ("aprobar", "apruebo", "approve", "approved", "si", "confirmar", "confirm"),
    "cancel": ("cancelar", "cancelo", "cancel", "rechazar", "rechazo", "reject", "no"),
}


@runtime_checkable
class ServiceCaller(Protocol):
    """Pure-Python abstraction over Home Assistant hass.services.async_call."""

    async def async_call(
        self,
        domain: str,
        service: str,
        service_data: Mapping[str, Any] | None = None,
        *,
        blocking: bool = True,
        return_response: bool = False,
    ) -> Mapping[str, Any] | None:
        """Invoke a Home Assistant service."""
        ...


@runtime_checkable
class EventSubscriber(Protocol):
    """Pure-Python abstraction over Home Assistant hass.bus.async_listen."""

    def async_listen(
        self,
        event_type: str,
        listener: Callable[[Any], Any],
    ) -> Callable[[], None]:
        """Register an event listener and return an unsubscribe callback."""
        ...


def _utc_now() -> datetime:
    return datetime.now(tz=UTC)


def _normalize_text(text: str) -> str:
    """Lowercase, collapse whitespace, and strip Spanish diacritics."""
    decomposed = unicodedata.normalize("NFKD", text)
    stripped = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    return " ".join(stripped.strip().lower().split())


def _extract_event_data(event: object) -> Mapping[str, Any]:
    """Extract event payload dict from a Mapping, envelope Mapping, or HA Event-like object."""
    if isinstance(event, Mapping):
        inner = event.get("data")
        if "event_type" in event and isinstance(inner, Mapping):
            return inner
        return event
    data = getattr(event, "data", None)
    if isinstance(data, Mapping):
        return data
    return {}


def _resolve_future_threadsafe(fut: asyncio.Future[Answer], answer: Answer) -> None:
    """Resolve an asyncio Future safely from either its owning loop or another thread."""
    if fut.done():
        return
    loop = fut.get_loop()
    try:
        running = asyncio.get_running_loop()
    except RuntimeError:
        running = None
    if running is loop:
        if not fut.done():
            fut.set_result(answer)
        return

    def _set_if_pending() -> None:
        if not fut.done():
            fut.set_result(answer)

    with contextlib.suppress(RuntimeError):
        loop.call_soon_threadsafe(_set_if_pending)


def parse_choice_reply(raw_reply: str, options: Sequence[Option]) -> str | None:
    """Deterministically map a WhatsApp/HA reply string to an Option.id (§12.2)."""
    if not options:
        return None
    norm = _normalize_text(raw_reply)
    if not norm:
        return None

    # 1. Exact Option.id or Option.label match
    for opt in options:
        if _normalize_text(opt.id) == norm:
            return opt.id
    for opt in options:
        if _normalize_text(opt.label) == norm:
            return opt.id

    # 2. Numeric index ("1", "2", "1. Dejar", "opcion 2")
    num_match = _LEADING_NUM_RE.match(norm)
    if num_match is not None:
        idx = int(num_match.group(1))
        if 1 <= idx <= len(options):
            return options[idx - 1].id

    # 3. Known Spanish/English policy & approval synonyms
    for opt in options:
        opt_id_norm = _normalize_text(opt.id)
        opt_label_norm = _normalize_text(opt.label)
        synonyms = _POLICY_SYNONYMS.get(opt_id_norm, ())
        if norm in synonyms:
            return opt.id
        for canonical, words in _POLICY_SYNONYMS.items():
            if norm in words and (canonical in opt_id_norm or canonical in opt_label_norm):
                return opt.id

    # 4. Generic affirmative / negative shortcuts against option semantics or binary choices
    if norm in _AFFIRMATIVE_TOKENS:
        for opt in options:
            opt_tokens = set(_normalize_text(f"{opt.id} {opt.label}").split())
            if opt_tokens & _AFFIRMATIVE_TOKENS:
                return opt.id
        if len(options) == 2:
            return options[0].id

    if norm in _NEGATIVE_TOKENS:
        for opt in options:
            opt_tokens = set(_normalize_text(f"{opt.id} {opt.label}").split())
            if opt_tokens & _NEGATIVE_TOKENS:
                return opt.id
        if len(options) == 2:
            return options[1].id

    return None


def _format_choice_prompt(text: str, options: Sequence[Option]) -> str:
    lines = [text.strip(), ""]
    for idx, opt in enumerate(options, start=1):
        desc = f" — {opt.description}" if opt.description else ""
        lines.append(f"{idx}. {opt.label}{desc}")
    return "\n".join(lines).strip()


def _split_service_name(full_service: str) -> tuple[str, str]:
    if "." not in full_service:
        raise ValueError(f"Expected 'domain.service', got {full_service!r}")
    domain, service = full_service.split(".", 1)
    if not domain or not service:
        raise ValueError(f"Invalid service name: {full_service!r}")
    return domain, service


@dataclass(slots=True)
class _PendingWhatsAppQuestion:
    question_id: str
    kind: str
    options: tuple[Option, ...]
    future: asyncio.Future[Answer]
    sent_message_ids: set[str]
    prompt: str = ""


class HaNotifyChannel(UserDialogChannel):
    """Phase 1 fallback UserDialogChannel via HA persistent + mobile notifications (§12.1)."""

    def __init__(
        self,
        service_caller: ServiceCaller,
        *,
        event_subscriber: EventSubscriber | None = None,
        mobile_notify_service: str | None = None,
        action_event_name: str = DEFAULT_ACTION_EVENT,
        reply_event_name: str = DEFAULT_DIALOG_REPLY_EVENT,
        title_prefix: str = "Grocery Hub",
        now_wall: Callable[[], datetime] | None = None,
    ) -> None:
        self._services = service_caller
        self._events = event_subscriber
        self._mobile_service = (
            _split_service_name(mobile_notify_service)
            if mobile_notify_service
            else None
        )
        self._action_event_name = action_event_name
        self._reply_event_name = reply_event_name
        self._title_prefix = title_prefix
        self._now_wall = now_wall or _utc_now
        self._answered: dict[str, Answer] = {}
        self._inflight: dict[str, asyncio.Future[Answer]] = {}

    async def notify(self, text: str, *, level: DialogLevel = "info") -> None:
        """Send persistent notification and optional mobile notification."""
        title = f"{self._title_prefix} ({level})"
        await self._services.async_call(
            "persistent_notification",
            "create",
            {"title": title, "message": text},
            blocking=True,
        )
        if self._mobile_service is not None:
            domain, service = self._mobile_service
            await self._services.async_call(
                domain,
                service,
                {"title": title, "message": text, "data": {"level": level}},
                blocking=True,
            )

    async def ask_choice(
        self,
        question_id: str,
        text: str,
        options: list[Option],
        timeout_s: int,
        default: str | None,
    ) -> Answer:
        """Ask an idempotent multiple-choice question via HA notifications."""
        if question_id in self._answered:
            return self._answered[question_id]
        if question_id in self._inflight:
            return await asyncio.shield(self._inflight[question_id])

        loop = asyncio.get_running_loop()
        fut: asyncio.Future[Answer] = loop.create_future()
        self._inflight[question_id] = fut

        unsubs: list[Callable[[], None]] = []
        try:
            if self._events is not None:

                def _on_event(raw_event: object) -> None:
                    if fut.done():
                        return
                    data = _extract_event_data(raw_event)
                    matched_id = self._match_choice_event(question_id, data, options)
                    if matched_id is not None:
                        _resolve_future_threadsafe(
                            fut,
                            Answer(
                                question_id=question_id,
                                value=matched_id,
                                timed_out=False,
                                answered_at=self._now_wall(),
                                channel="ha_notify",
                            ),
                        )

                unsubs.append(self._events.async_listen(self._action_event_name, _on_event))
                if self._reply_event_name != self._action_event_name:
                    unsubs.append(
                        self._events.async_listen(self._reply_event_name, _on_event)
                    )

            prompt = _format_choice_prompt(text, options)
            notification_id = f"grocery_hub_{question_id}"
            await self._services.async_call(
                "persistent_notification",
                "create",
                {
                    "title": f"{self._title_prefix} — Action Required",
                    "message": prompt,
                    "notification_id": notification_id,
                },
                blocking=True,
            )

            if self._mobile_service is not None:
                domain, service = self._mobile_service
                actions = [
                    {
                        "action": f"grocery_hub:{question_id}:{opt.id}",
                        "title": opt.label,
                    }
                    for opt in options
                ]
                await self._services.async_call(
                    domain,
                    service,
                    {
                        "title": self._title_prefix,
                        "message": prompt,
                        "data": {"tag": notification_id, "actions": actions},
                    },
                    blocking=True,
                )

            if self._events is None or timeout_s <= 0:
                answer = Answer(
                    question_id=question_id,
                    value=default,
                    timed_out=True,
                    answered_at=self._now_wall(),
                    channel="ha_notify",
                )
            else:
                try:
                    answer = await asyncio.wait_for(fut, timeout=float(timeout_s))
                except TimeoutError:
                    answer = Answer(
                        question_id=question_id,
                        value=default,
                        timed_out=True,
                        answered_at=self._now_wall(),
                        channel="ha_notify",
                    )

            if not fut.done():
                fut.set_result(answer)
            self._answered[question_id] = answer
            return answer
        except BaseException as exc:
            if not fut.done():
                if isinstance(exc, asyncio.CancelledError):
                    fut.cancel()
                else:
                    fut.set_exception(exc)
                    fut.exception()
            raise
        finally:
            self._inflight.pop(question_id, None)
            for unsub in unsubs:
                unsub()

    async def ask_text(
        self,
        question_id: str,
        text: str,
        timeout_s: int,
    ) -> Answer:
        """Ask an idempotent free-text question via HA notifications."""
        if question_id in self._answered:
            return self._answered[question_id]
        if question_id in self._inflight:
            return await asyncio.shield(self._inflight[question_id])

        loop = asyncio.get_running_loop()
        fut: asyncio.Future[Answer] = loop.create_future()
        self._inflight[question_id] = fut

        unsubs: list[Callable[[], None]] = []
        try:
            if self._events is not None:

                def _on_reply(raw_event: object) -> None:
                    if fut.done():
                        return
                    data = _extract_event_data(raw_event)
                    if str(data.get("question_id", "")) != question_id:
                        return
                    reply = data.get("reply") or data.get("text") or data.get("value")
                    if isinstance(reply, str) and reply.strip():
                        _resolve_future_threadsafe(
                            fut,
                            Answer(
                                question_id=question_id,
                                value=reply.strip(),
                                timed_out=False,
                                answered_at=self._now_wall(),
                                channel="ha_notify",
                            ),
                        )

                unsubs.append(self._events.async_listen(self._reply_event_name, _on_reply))

            notification_id = f"grocery_hub_{question_id}"
            await self._services.async_call(
                "persistent_notification",
                "create",
                {
                    "title": f"{self._title_prefix} — Input Required",
                    "message": text,
                    "notification_id": notification_id,
                },
                blocking=True,
            )

            if self._mobile_service is not None:
                domain, service = self._mobile_service
                await self._services.async_call(
                    domain,
                    service,
                    {
                        "title": self._title_prefix,
                        "message": text,
                        "data": {"tag": notification_id},
                    },
                    blocking=True,
                )

            if self._events is None or timeout_s <= 0:
                answer = Answer(
                    question_id=question_id,
                    value=None,
                    timed_out=True,
                    answered_at=self._now_wall(),
                    channel="ha_notify",
                )
            else:
                try:
                    answer = await asyncio.wait_for(fut, timeout=float(timeout_s))
                except TimeoutError:
                    answer = Answer(
                        question_id=question_id,
                        value=None,
                        timed_out=True,
                        answered_at=self._now_wall(),
                        channel="ha_notify",
                    )

            if not fut.done():
                fut.set_result(answer)
            self._answered[question_id] = answer
            return answer
        except BaseException as exc:
            if not fut.done():
                if isinstance(exc, asyncio.CancelledError):
                    fut.cancel()
                else:
                    fut.set_exception(exc)
                    fut.exception()
            raise
        finally:
            self._inflight.pop(question_id, None)
            for unsub in unsubs:
                unsub()

    @staticmethod
    def _match_choice_event(
        question_id: str,
        data: Mapping[str, Any],
        options: Sequence[Option],
    ) -> str | None:
        action = data.get("action")
        if isinstance(action, str):
            prefix = f"grocery_hub:{question_id}:"
            if action.startswith(prefix):
                candidate = action[len(prefix) :]
                return parse_choice_reply(candidate, options)

        event_qid = data.get("question_id")
        if event_qid == question_id:
            raw = data.get("value") or data.get("reply") or data.get("action")
            if isinstance(raw, str):
                return parse_choice_reply(raw, options)
        return None


class WhatsAppOwnerChannel(UserDialogChannel):
    """Primary UserDialogChannel supporting DM & group WhatsApp targets (§12.2)."""

    def __init__(
        self,
        service_caller: ServiceCaller,
        event_subscriber: EventSubscriber,
        owner_target: str | RedactedSecret,
        *,
        account: str | RedactedSecret | None = None,
        buttons_as_polls: bool = False,
        accept_self_messages: bool = False,
        authorized_owner_numbers: Sequence[str | RedactedSecret] = (),
        authorized_owner_lids: Sequence[str | RedactedSecret] = (),
        approval_mode: WhatsAppApprovalMode = "owner_only",
        send_schema: WhatsAppSendSchema = "faserf",
        on_incoming_message: Callable[[IncomingWhatsAppMessage], Awaitable[None] | None]
        | None = None,
        llm_assistant: LocalLlmAssistant | None = None,
        now_wall: Callable[[], datetime] | None = None,
        logger: logging.Logger | None = None,
    ) -> None:
        self._services = service_caller
        self._events = event_subscriber
        self._owner_target = (
            owner_target
            if isinstance(owner_target, RedactedSecret)
            else RedactedSecret(owner_target)
        )
        if not self._owner_target.reveal().strip():
            raise ValueError("WhatsAppOwnerChannel requires non-empty owner_target")
        self._target_jid = normalize_whatsapp_jid(self._owner_target.reveal())
        self._is_group = is_group_jid(self._target_jid)
        self._owner_digits = extract_phone_digits(self._owner_target.reveal())
        self._account: RedactedSecret | None = (
            account
            if isinstance(account, RedactedSecret) or account is None
            else RedactedSecret(account)
        )
        self._authorized_owners: tuple[RedactedSecret, ...] = tuple(
            o if isinstance(o, RedactedSecret) else RedactedSecret(o)
            for o in authorized_owner_numbers
            if (o.reveal() if isinstance(o, RedactedSecret) else o).strip()
        )
        if self._authorized_owners:
            self._owner_digits_set: frozenset[str] = frozenset(
                extract_phone_digits(o.reveal()) for o in self._authorized_owners
            )
        elif not self._is_group:
            self._owner_digits_set = frozenset({self._owner_digits})
        else:
            self._owner_digits_set = frozenset()

        self._authorized_owner_lids: tuple[RedactedSecret, ...] = ()
        self._owner_lid_digits_set: frozenset[str] = frozenset()
        self.set_authorized_owner_lids(authorized_owner_lids)

        self._approval_mode: WhatsAppApprovalMode = approval_mode
        self._send_schema: WhatsAppSendSchema = send_schema
        self._on_incoming_message = on_incoming_message
        self._llm_assistant = llm_assistant
        self._buttons_as_polls = buttons_as_polls
        self._accept_self_messages = accept_self_messages
        self._now_wall = now_wall or _utc_now
        self._logger = logger or _LOGGER

        self._answered: dict[str, Answer] = {}
        self._pending: dict[str, _PendingWhatsAppQuestion] = {}
        self._pending_order: list[str] = []
        self._unsubs: list[Callable[[], None]] = []
        self._seen_message_ids: deque[str] = deque(maxlen=256)
        self._bot_sent_message_ids: deque[str] = deque(maxlen=256)
        self._ingest_tasks: set[asyncio.Task[Any]] = set()
        self._detected_client_id: RedactedSecret | None = None
        self._notified_unauth_qids: set[str] = set()

    @property
    def is_group_target(self) -> bool:
        """Return True when this channel targets a WhatsApp group (`@g.us`)."""
        return self._is_group

    def set_send_schema(self, schema: WhatsAppSendSchema) -> None:
        """Select outgoing WhatsApp service payload schema (`faserf` or `addon_v1`)."""
        self._send_schema = schema

    def set_account(self, account: str | RedactedSecret | None) -> None:
        """Set or replace the outgoing WhatsApp account / clientId."""
        if account is None:
            self._account = None
        elif isinstance(account, RedactedSecret):
            self._account = account if account.reveal().strip() else None
        else:
            clean = account.strip()
            self._account = RedactedSecret(clean) if clean else None

    def set_authorized_owner_lids(
        self, owner_lids: Sequence[str | RedactedSecret]
    ) -> None:
        """Update resolved group owner/superadmin `@lid` identifiers safely."""
        lids = tuple(
            lid if isinstance(lid, RedactedSecret) else RedactedSecret(lid)
            for lid in owner_lids
            if (lid.reveal() if isinstance(lid, RedactedSecret) else lid).strip()
        )
        self._authorized_owner_lids = lids
        self._owner_lid_digits_set = frozenset(
            extract_phone_digits(lid.reveal()) for lid in lids
        )

    def start_listening(self) -> None:
        """Attach event listeners immediately (used for passive WhatsApp ingest)."""
        self._ensure_listeners()

    def __repr__(self) -> str:
        return (
            f"WhatsAppOwnerChannel(owner_target={REDACTED_PLACEHOLDER!r}, "
            f"is_group={self._is_group!r}, buttons_as_polls={self._buttons_as_polls!r})"
        )

    def _redact(self, message: str) -> str:
        return redact_text(message, extra_secrets=self.redaction_secrets())

    def redaction_secrets(self) -> tuple[RedactedSecret, ...]:
        """Return opaque secret tokens (target, account, owners) for log scrubbing."""
        secrets_list: list[RedactedSecret] = [self._owner_target]
        if self._account is not None:
            secrets_list.append(self._account)
        if self._detected_client_id is not None:
            secrets_list.append(self._detected_client_id)
        secrets_list.extend(self._authorized_owners)
        secrets_list.extend(self._authorized_owner_lids)
        return tuple(secrets_list)

    def _ensure_listeners(self) -> None:
        if self._unsubs:
            return
        self._unsubs.append(
            self._events.async_listen(
                WHATSAPP_BUTTON_PRESSED_EVENT,
                self._on_button_pressed,
            )
        )
        self._unsubs.append(
            self._events.async_listen(
                WHATSAPP_MESSAGE_RECEIVED_EVENT,
                self._on_message_received,
            )
        )
        self._unsubs.append(
            self._events.async_listen(
                NEW_WHATSAPP_MESSAGE_EVENT,
                self._on_message_received,
            )
        )

    def close(self) -> None:
        """Unsubscribe from HA WhatsApp events and cancel background ingest callbacks."""
        while self._unsubs:
            unsub = self._unsubs.pop()
            unsub()
        for task in list(self._ingest_tasks):
            task.cancel()
        self._ingest_tasks.clear()

    def _base_payload(self) -> dict[str, Any]:
        payload: dict[str, Any] = {"target": self._owner_target.reveal()}
        if self._account is not None and self._account.reveal().strip():
            payload["account"] = self._account.reveal()
        return payload

    def _addon_v1_payload(self, body: str) -> dict[str, Any]:
        if self._account is not None and self._account.reveal().strip():
            client_id = normalize_whatsapp_jid(self._account.reveal())
        elif self._detected_client_id is not None and self._detected_client_id.reveal().strip():
            client_id = self._detected_client_id.reveal().strip()
        else:
            client_id = "default"
        return {
            "clientId": client_id,
            "to": self._target_jid,
            "body": {"text": body},
        }

    def _capture_client_id(self, data: Mapping[str, Any]) -> None:
        raw_cid = data.get("clientId")
        if isinstance(raw_cid, str) and raw_cid.strip():
            self._detected_client_id = RedactedSecret(raw_cid.strip())

    def _schedule_unauth_notice(self, data: Mapping[str, Any], question_id: str) -> None:
        if question_id in self._notified_unauth_qids:
            return
        self._notified_unauth_qids.add(question_id)

        candidates = self._extract_sender_candidates(data)
        if candidates and all("@lid" in c.lower() for c in candidates):
            notice_text = (
                "Solo un propietario autorizado puede aprobar este plan. "
                "WhatsApp envió un identificador privado (@lid) que no coincide con los números "
                "autorizados; cambia 'Modo de aprobación' a 'Cualquier miembro del grupo' en "
                "Opciones de Grocery Hub o aprueba desde Home Assistant."
            )
        else:
            notice_text = "Solo un propietario autorizado puede aprobar este plan."

        async def _send_notice() -> None:
            with contextlib.suppress(Exception):
                await self.notify(notice_text, level="warning")

        def _create_notice_task(loop: asyncio.AbstractEventLoop) -> None:
            task: asyncio.Task[None] = loop.create_task(_send_notice())
            self._ingest_tasks.add(task)
            task.add_done_callback(self._ingest_tasks.discard)

        try:
            running_loop = asyncio.get_running_loop()
            _create_notice_task(running_loop)
        except RuntimeError:
            pending = self._pending.get(question_id)
            if pending is not None and not pending.future.done():
                target_loop = pending.future.get_loop()
                with contextlib.suppress(RuntimeError):
                    target_loop.call_soon_threadsafe(_create_notice_task, target_loop)

    @staticmethod
    def _extract_event_key(data: Mapping[str, Any]) -> Mapping[str, Any]:
        raw = data.get("raw")
        if isinstance(raw, Mapping):
            raw_key = raw.get("key")
            if isinstance(raw_key, Mapping):
                return raw_key
        top_key = data.get("key")
        if isinstance(top_key, Mapping):
            return top_key
        return {}

    @classmethod
    def _extract_message_id(cls, data: Mapping[str, Any]) -> str | None:
        top_id = data.get("id")
        if isinstance(top_id, str) and top_id.strip():
            return top_id.strip()
        key = cls._extract_event_key(data)
        key_id = key.get("id")
        if isinstance(key_id, str) and key_id.strip():
            return key_id.strip()
        return None

    @classmethod
    def _is_from_me(cls, data: Mapping[str, Any]) -> bool:
        if bool(data.get("from_me")) or data.get("sender") == "me":
            return True
        key = cls._extract_event_key(data)
        return bool(key.get("fromMe"))

    @classmethod
    def _extract_sender_candidates(cls, data: Mapping[str, Any]) -> list[str]:
        key = cls._extract_event_key(data)
        raw_candidates = (
            data.get("sender_number"),
            data.get("person_number"),
            data.get("person_jid"),
            data.get("raw_sender"),
            data.get("sender"),
            key.get("participantAlt"),
            key.get("participant"),
        )
        out: list[str] = []
        for item in raw_candidates:
            if isinstance(item, str) and item.strip() and item.strip() != "me":
                out.append(item.strip())
        return out

    @classmethod
    def _extract_chat_jid(cls, data: Mapping[str, Any]) -> str | None:
        key = cls._extract_event_key(data)
        remote_jid = key.get("remoteJid")
        if isinstance(remote_jid, str) and remote_jid.strip():
            return normalize_whatsapp_jid(remote_jid)
        for field_name in ("chat_jid", "group_jid", "chat_id", "from"):
            val = data.get(field_name)
            if isinstance(val, str) and val.strip() and val.strip() != "me":
                return normalize_whatsapp_jid(val)
        return None

    def _matches_channel_scope(self, data: Mapping[str, Any]) -> bool:
        if self._is_from_me(data) and not self._accept_self_messages:
            return False

        msg_id = self._extract_message_id(data)
        if msg_id is not None and msg_id in self._bot_sent_message_ids:
            return False

        chat_jid = self._extract_chat_jid(data)
        if self._is_group:
            if bool(data.get("is_group")) is False and chat_jid is None:
                return False
            return (
                chat_jid is not None
                and chat_jid.casefold() == self._target_jid.casefold()
            )

        # Direct message channel: reject unrelated group events and check DM sender
        if bool(data.get("is_group")) or (chat_jid is not None and is_group_jid(chat_jid)):
            return False
        sender_candidates = self._extract_sender_candidates(data)
        if not sender_candidates:
            return True
        return any(
            extract_phone_digits(cand) in self._owner_digits_set
            for cand in sender_candidates
        )

    def _is_authorized_for_question(
        self,
        data: Mapping[str, Any],
        question_id: str,
    ) -> bool:
        if not self._matches_channel_scope(data):
            return False
        if not self._is_group:
            return True
        if self._approval_mode == "any_group_member":
            return True
        if not question_id.startswith(OWNER_ONLY_QUESTION_PREFIXES):
            return True
        allowed_digits = self._owner_digits_set | self._owner_lid_digits_set
        if not allowed_digits:
            return True
        sender_candidates = self._extract_sender_candidates(data)
        return any(
            extract_phone_digits(cand) in allowed_digits
            for cand in sender_candidates
        )

    @staticmethod
    def _extract_quoted_message_id(data: Mapping[str, Any]) -> str | None:
        for key in ("quoted_message_id", "quote", "reply_to", "stanza_id"):
            val = data.get(key)
            if isinstance(val, str) and val:
                return val

        raw = data.get("raw")
        msg = raw.get("message") if isinstance(raw, Mapping) else data.get("message")
        if isinstance(msg, Mapping):
            poll_update = msg.get("pollUpdateMessage")
            if isinstance(poll_update, Mapping):
                creation_key = poll_update.get("pollCreationMessageKey")
                if isinstance(creation_key, Mapping):
                    pid = creation_key.get("id")
                    if isinstance(pid, str) and pid:
                        return pid
            for msg_key in (
                "extendedTextMessage",
                "buttonsResponseMessage",
                "listResponseMessage",
                "templateButtonReplyMessage",
            ):
                sub = msg.get(msg_key)
                if isinstance(sub, Mapping):
                    ctx = sub.get("contextInfo")
                    if isinstance(ctx, Mapping):
                        stanza = ctx.get("stanzaId")
                        if isinstance(stanza, str) and stanza:
                            return stanza
        return None

    @staticmethod
    def _extract_reply_candidates(data: Mapping[str, Any]) -> list[str]:
        candidates: list[str] = []

        vote = data.get("vote")
        if isinstance(vote, Sequence) and not isinstance(vote, str | bytes):
            for entry in vote:
                if isinstance(entry, str) and entry.strip():
                    candidates.append(entry.strip())

        for key in ("content", "text", "body", "caption"):
            val = data.get(key)
            if isinstance(val, str) and val.strip():
                candidates.append(val.strip())

        msg_val = data.get("message")
        if isinstance(msg_val, str) and msg_val.strip():
            candidates.append(msg_val.strip())

        raw = data.get("raw")
        raw_msg = raw.get("message") if isinstance(raw, Mapping) else msg_val
        if isinstance(raw_msg, Mapping):
            conv = raw_msg.get("conversation")
            if isinstance(conv, str) and conv.strip():
                candidates.append(conv.strip())
            ext = raw_msg.get("extendedTextMessage")
            if isinstance(ext, Mapping):
                ext_text = ext.get("text")
                if isinstance(ext_text, str) and ext_text.strip():
                    candidates.append(ext_text.strip())

        return candidates

    def _find_target_question(
        self,
        data: Mapping[str, Any],
        *,
        button_id: str | None = None,
    ) -> _PendingWhatsAppQuestion | None:
        quoted_id = self._extract_quoted_message_id(data)
        if quoted_id is not None:
            for qid in reversed(self._pending_order):
                pending = self._pending.get(qid)
                if pending is not None and quoted_id in pending.sent_message_ids:
                    return pending

        if button_id is not None:
            for qid in reversed(self._pending_order):
                pending = self._pending.get(qid)
                if pending is not None and any(
                    opt.id == button_id for opt in pending.options
                ):
                    return pending
            for qid in reversed(self._pending_order):
                pending = self._pending.get(qid)
                prefix = f"{qid}:"
                if (
                    pending is not None
                    and button_id.startswith(prefix)
                    and parse_choice_reply(button_id[len(prefix) :], pending.options)
                    is not None
                ):
                    return pending

        for qid in reversed(self._pending_order):
            pending = self._pending.get(qid)
            if pending is not None and not pending.future.done():
                return pending
        return None

    def _on_button_pressed(self, raw_event: object) -> None:
        data = _extract_event_data(raw_event)
        if not self._matches_channel_scope(data):
            return
        self._capture_client_id(data)
        raw_button_id = data.get("button_id")
        if not isinstance(raw_button_id, str) or not raw_button_id.strip():
            return
        button_id = raw_button_id.strip()

        pending = self._find_target_question(data, button_id=button_id)
        if pending is None or pending.future.done() or pending.kind != "choice":
            return

        matched = parse_choice_reply(button_id, pending.options)
        if matched is None:
            prefix = f"{pending.question_id}:"
            if button_id.startswith(prefix):
                matched = parse_choice_reply(
                    button_id[len(prefix) :], pending.options
                )
        if matched is None:
            return
        if not self._is_authorized_for_question(data, pending.question_id):
            self._schedule_unauth_notice(data, pending.question_id)
            return
        _resolve_future_threadsafe(
            pending.future,
            Answer(
                question_id=pending.question_id,
                value=matched,
                timed_out=False,
                answered_at=self._now_wall(),
                channel="whatsapp",
            ),
        )

    def _dispatch_incoming_message(
        self,
        data: Mapping[str, Any],
        text: str,
        msg_id: str | None,
    ) -> None:
        if self._on_incoming_message is None or not text.strip():
            return
        candidates = self._extract_sender_candidates(data)
        sender_id = candidates[0] if candidates else self._target_jid
        raw_name = data.get("sender_name") or data.get("pushName")
        sender_name = (
            str(raw_name).strip() if isinstance(raw_name, str) and raw_name.strip() else None
        )
        incoming = IncomingWhatsAppMessage(
            message_id=msg_id,
            chat_jid=self._extract_chat_jid(data) or self._target_jid,
            sender_id=sender_id,
            sender_name=sender_name,
            text=text.strip(),
            is_group=self._is_group,
            received_at=self._now_wall(),
        )
        result = self._on_incoming_message(incoming)
        if result is not None:
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                return

            async def _run_awaitable(awaitable: Awaitable[None]) -> None:
                await awaitable

            task: asyncio.Task[None] = loop.create_task(_run_awaitable(result))
            self._ingest_tasks.add(task)
            task.add_done_callback(self._ingest_tasks.discard)

    def _on_message_received(self, raw_event: object) -> None:
        data = _extract_event_data(raw_event)
        if not self._matches_channel_scope(data):
            return
        self._capture_client_id(data)
        event_type = str(data.get("type", "message")).lower()
        if event_type in {"config", "state", "presence"}:
            return

        msg_id = self._extract_message_id(data)
        if msg_id is not None:
            if msg_id in self._seen_message_ids:
                return
            self._seen_message_ids.append(msg_id)

        candidates = self._extract_reply_candidates(data)
        if not candidates:
            return

        quoted_id = self._extract_quoted_message_id(data)
        target_pending: _PendingWhatsAppQuestion | None = None
        if quoted_id is not None:
            target_pending = self._find_target_question(data)
        else:
            for qid in reversed(self._pending_order):
                pending = self._pending.get(qid)
                if pending is not None and not pending.future.done():
                    target_pending = pending
                    break

        if target_pending is not None and not target_pending.future.done():
            if not self._is_authorized_for_question(data, target_pending.question_id):
                looks_like_answer = (
                    any(
                        parse_choice_reply(c, target_pending.options) is not None
                        for c in candidates
                    )
                    if target_pending.kind == "choice"
                    else bool(candidates)
                )
                if looks_like_answer:
                    self._schedule_unauth_notice(data, target_pending.question_id)
                return
            if target_pending.kind == "choice":
                for candidate in candidates:
                    matched = parse_choice_reply(candidate, target_pending.options)
                    if matched is not None:
                        _resolve_future_threadsafe(
                            target_pending.future,
                            Answer(
                                question_id=target_pending.question_id,
                                value=matched,
                                timed_out=False,
                                answered_at=self._now_wall(),
                                channel="whatsapp",
                            ),
                        )
                        return
                if self._llm_assistant is not None:
                    self._schedule_llm_choice_reply(
                        target_pending,
                        candidates[0],
                        data,
                        msg_id,
                    )
                    return
            else:
                _resolve_future_threadsafe(
                    target_pending.future,
                    Answer(
                        question_id=target_pending.question_id,
                        value=candidates[0],
                        timed_out=False,
                        answered_at=self._now_wall(),
                        channel="whatsapp",
                    ),
                )
                return

        if not data.get("vote"):
            self._dispatch_incoming_message(data, candidates[0], msg_id)

    def _schedule_llm_choice_reply(
        self,
        pending: _PendingWhatsAppQuestion,
        raw_text: str,
        data: Mapping[str, Any],
        msg_id: str | None,
    ) -> None:
        if self._llm_assistant is None:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return

        async def _try_resolve() -> None:
            if self._llm_assistant is None or pending.future.done():
                return
            res = await self._llm_assistant.parse_whatsapp_message(
                raw_text,
                pending_question=pending.prompt,
                pending_options=pending.options,
            )
            if res is None or pending.future.done():
                return
            if res.intent == "choice_reply" and res.choice_id is not None:
                valid_ids = {opt.id for opt in pending.options}
                if res.choice_id in valid_ids:
                    _resolve_future_threadsafe(
                        pending.future,
                        Answer(
                            question_id=pending.question_id,
                            value=res.choice_id,
                            timed_out=False,
                            answered_at=self._now_wall(),
                            channel="whatsapp",
                        ),
                    )
                    return
            if res.intent == "shopping_list":
                self._dispatch_incoming_message(data, raw_text, msg_id)

        task: asyncio.Task[None] = loop.create_task(_try_resolve())
        self._ingest_tasks.add(task)
        task.add_done_callback(self._ingest_tasks.discard)

    def _record_sent_ids(
        self,
        pending: _PendingWhatsAppQuestion | None,
        response: Mapping[str, Any] | None,
    ) -> None:
        if response is None:
            return
        msg_id = response.get("message_id")
        if isinstance(msg_id, str) and msg_id:
            self._bot_sent_message_ids.append(msg_id)
            if pending is not None:
                pending.sent_message_ids.add(msg_id)
        msg_ids = response.get("message_ids")
        if isinstance(msg_ids, Sequence) and not isinstance(msg_ids, str | bytes):
            for entry in msg_ids:
                if isinstance(entry, str) and entry:
                    self._bot_sent_message_ids.append(entry)
                    if pending is not None:
                        pending.sent_message_ids.add(entry)

    async def _send_plain_message(
        self,
        body: str,
        *,
        pending: _PendingWhatsAppQuestion | None = None,
    ) -> None:
        if self._send_schema == "addon_v1":
            resp = await self._services.async_call(
                "whatsapp",
                "send_message",
                self._addon_v1_payload(body),
                blocking=True,
                return_response=False,
            )
            self._record_sent_ids(pending, resp)
            return

        payload = self._base_payload()
        payload["message"] = body
        resp = await self._services.async_call(
            "whatsapp",
            "send_message",
            payload,
            blocking=True,
            return_response=True,
        )
        self._record_sent_ids(pending, resp)

    async def notify(self, text: str, *, level: DialogLevel = "info") -> None:
        """Send a plain text WhatsApp notification to the configured DM or group."""
        prefix = {
            "info": "[INFO]",
            "warning": "[AVISO]",
            "error": "[ALERTA]",
        }[level]
        await self._send_plain_message(f"{prefix} {text}")

    async def _send_choice_message(
        self,
        pending: _PendingWhatsAppQuestion,
        text: str,
        options: Sequence[Option],
    ) -> None:
        prompt = _format_choice_prompt(text, options)

        if self._send_schema == "addon_v1" or not self._buttons_as_polls:
            await self._send_plain_message(
                f"{prompt}\n\nResponde con el número (1, 2, ...).",
                pending=pending,
            )
            return

        # <=3 options: whatsapp.send_buttons when buttons_as_polls=True (or fallback to poll/text)
        if 1 <= len(options) <= 3 and self._buttons_as_polls:
            buttons_payload = self._base_payload()
            buttons_payload["message"] = prompt
            buttons_payload["buttons"] = [
                {"id": opt.id, "displayText": opt.label} for opt in options
            ]
            buttons_payload["footer"] = "Responde tocando o escribiendo el número (1, 2, ...)"
            try:
                resp = await self._services.async_call(
                    "whatsapp",
                    "send_buttons",
                    buttons_payload,
                    blocking=True,
                    return_response=True,
                )
                self._record_sent_ids(pending, resp)
                return
            except Exception as exc:
                self._logger.warning(
                    "whatsapp.send_buttons failed (%s); falling back to poll/text",
                    self._redact(str(exc)),
                )

        # 2..12 unique options: whatsapp.send_poll
        poll_labels = [f"{idx}. {opt.label}" for idx, opt in enumerate(options, start=1)]
        if 2 <= len(poll_labels) <= 12:
            poll_payload = self._base_payload()
            poll_payload["question"] = text.strip()
            poll_payload["options"] = poll_labels
            poll_payload["allow_multiple_responses"] = False
            try:
                resp = await self._services.async_call(
                    "whatsapp",
                    "send_poll",
                    poll_payload,
                    blocking=True,
                    return_response=True,
                )
                self._record_sent_ids(pending, resp)
                return
            except Exception as exc:
                self._logger.warning(
                    "whatsapp.send_poll failed (%s); falling back to send_message",
                    self._redact(str(exc)),
                )

        # Fallback: plain whatsapp.send_message with numbered options
        await self._send_plain_message(
            f"{prompt}\n\nResponde con el número o palabra clave.",
            pending=pending,
        )

    async def ask_choice(
        self,
        question_id: str,
        text: str,
        options: list[Option],
        timeout_s: int,
        default: str | None,
    ) -> Answer:
        """Ask an idempotent multiple-choice question via WhatsApp."""
        if question_id in self._answered:
            return self._answered[question_id]
        existing = self._pending.get(question_id)
        if existing is not None:
            return await asyncio.shield(existing.future)

        self._ensure_listeners()
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[Answer] = loop.create_future()
        pending = _PendingWhatsAppQuestion(
            question_id=question_id,
            kind="choice",
            options=tuple(options),
            future=fut,
            sent_message_ids=set(),
            prompt=text,
        )
        self._pending[question_id] = pending
        self._pending_order.append(question_id)

        try:
            await self._send_choice_message(pending, text, options)
            if timeout_s <= 0:
                answer = Answer(
                    question_id=question_id,
                    value=default,
                    timed_out=True,
                    answered_at=self._now_wall(),
                    channel="whatsapp",
                )
            else:
                try:
                    answer = await asyncio.wait_for(fut, timeout=float(timeout_s))
                except TimeoutError:
                    answer = Answer(
                        question_id=question_id,
                        value=default,
                        timed_out=True,
                        answered_at=self._now_wall(),
                        channel="whatsapp",
                    )

            if not fut.done():
                fut.set_result(answer)
            self._answered[question_id] = answer
            return answer
        except BaseException as exc:
            if not fut.done():
                if isinstance(exc, asyncio.CancelledError):
                    fut.cancel()
                else:
                    fut.set_exception(exc)
                    fut.exception()
            raise
        finally:
            self._pending.pop(question_id, None)
            self._notified_unauth_qids.discard(question_id)
            if question_id in self._pending_order:
                self._pending_order.remove(question_id)

    async def ask_text(
        self,
        question_id: str,
        text: str,
        timeout_s: int,
    ) -> Answer:
        """Ask an idempotent free-text question via WhatsApp."""
        if question_id in self._answered:
            return self._answered[question_id]
        existing = self._pending.get(question_id)
        if existing is not None:
            return await asyncio.shield(existing.future)

        self._ensure_listeners()
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[Answer] = loop.create_future()
        pending = _PendingWhatsAppQuestion(
            question_id=question_id,
            kind="text",
            options=(),
            future=fut,
            sent_message_ids=set(),
        )
        self._pending[question_id] = pending
        self._pending_order.append(question_id)

        try:
            await self._send_plain_message(text, pending=pending)

            if timeout_s <= 0:
                answer = Answer(
                    question_id=question_id,
                    value=None,
                    timed_out=True,
                    answered_at=self._now_wall(),
                    channel="whatsapp",
                )
            else:
                try:
                    answer = await asyncio.wait_for(fut, timeout=float(timeout_s))
                except TimeoutError:
                    answer = Answer(
                        question_id=question_id,
                        value=None,
                        timed_out=True,
                        answered_at=self._now_wall(),
                        channel="whatsapp",
                    )

            if not fut.done():
                fut.set_result(answer)
            self._answered[question_id] = answer
            return answer
        except BaseException as exc:
            if not fut.done():
                if isinstance(exc, asyncio.CancelledError):
                    fut.cancel()
                else:
                    fut.set_exception(exc)
                    fut.exception()
            raise
        finally:
            self._pending.pop(question_id, None)
            self._notified_unauth_qids.discard(question_id)
            if question_id in self._pending_order:
                self._pending_order.remove(question_id)

class FallbackDialogChannel(UserDialogChannel):
    """Tries primary channel (WhatsApp) and falls back to HA notify on failure (§12.1)."""

    def __init__(
        self,
        primary: UserDialogChannel,
        fallback: UserDialogChannel,
        *,
        logger: logging.Logger | None = None,
        on_fallback: Callable[[str, Exception], Awaitable[None] | None] | None = None,
    ) -> None:
        self._primary = primary
        self._fallback = fallback
        self._logger = logger or _LOGGER
        self._on_fallback = on_fallback
        self._answered: dict[str, Answer] = {}

    async def _notify_fallback_hook(self, op: str, exc: Exception) -> None:
        secrets_fn = getattr(self._primary, "redaction_secrets", None)
        extra_secrets: tuple[RedactedSecret, ...] = (
            tuple(secrets_fn()) if callable(secrets_fn) else ()
        )
        self._logger.warning(
            "Primary dialog channel failed during %s (%s); using fallback channel",
            op,
            redact_text(str(exc), extra_secrets=extra_secrets),
        )
        if self._on_fallback is not None:
            res = self._on_fallback(op, exc)
            if res is not None:
                await res

    async def notify(self, text: str, *, level: DialogLevel = "info") -> None:
        """Send notification via primary channel, falling back on error."""
        try:
            await self._primary.notify(text, level=level)
        except Exception as exc:
            await self._notify_fallback_hook("notify", exc)
            await self._fallback.notify(text, level=level)

    async def ask_choice(
        self,
        question_id: str,
        text: str,
        options: list[Option],
        timeout_s: int,
        default: str | None,
    ) -> Answer:
        """Ask idempotent choice via primary channel, falling back on error."""
        if question_id in self._answered:
            return self._answered[question_id]
        try:
            answer = await self._primary.ask_choice(
                question_id, text, options, timeout_s, default
            )
        except Exception as exc:
            await self._notify_fallback_hook("ask_choice", exc)
            answer = await self._fallback.ask_choice(
                question_id, text, options, timeout_s, default
            )
        self._answered[question_id] = answer
        return answer

    async def ask_text(
        self,
        question_id: str,
        text: str,
        timeout_s: int,
    ) -> Answer:
        """Ask idempotent text question via primary channel, falling back on error."""
        if question_id in self._answered:
            return self._answered[question_id]
        try:
            answer = await self._primary.ask_text(question_id, text, timeout_s)
        except Exception as exc:
            await self._notify_fallback_hook("ask_text", exc)
            answer = await self._fallback.ask_text(question_id, text, timeout_s)
        self._answered[question_id] = answer
        return answer
