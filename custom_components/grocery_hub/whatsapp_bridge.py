"""Home Assistant WhatsApp integration discovery and schema bridge (§12, §14)."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

import aiohttp

from .core.whatsapp_groups import (
    WhatsAppGroup,
    WhatsAppGroupDiscoveryClient,
    extract_phone_digits,
    parse_whatsapp_groups_payload,
)

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant  # type: ignore[import-not-found]

    from .core.dialog_channels import WhatsAppSendSchema

_LOGGER = logging.getLogger(__name__)
WHATSAPP_DOMAIN = "whatsapp"


def _entry_session_id(entry: Any) -> str:  # noqa: ANN401
    data = getattr(entry, "data", {}) or {}
    options = getattr(entry, "options", {}) or {}
    sid = options.get("session_id") or data.get("session_id") or "default"
    return str(sid).strip() or "default"


def _entry_url(entry: Any) -> str:  # noqa: ANN401
    data = getattr(entry, "data", {}) or {}
    options = getattr(entry, "options", {}) or {}
    return str(options.get("url") or data.get("url") or "").strip()


def _entry_api_key(entry: Any) -> str:  # noqa: ANN401
    data = getattr(entry, "data", {}) or {}
    options = getattr(entry, "options", {}) or {}
    return str(options.get("api_key") or data.get("api_key") or "").strip()


async def async_discover_whatsapp_accounts(hass: HomeAssistant) -> list[dict[str, Any]]:
    """Discover configured Home Assistant WhatsApp entries and associated numbers."""
    accounts: list[dict[str, Any]] = []
    config_entries = getattr(hass, "config_entries", None)
    entries = (
        list(config_entries.async_entries(WHATSAPP_DOMAIN))
        if config_entries is not None and hasattr(config_entries, "async_entries")
        else []
    )

    entity_numbers: list[str] = []
    states = getattr(hass, "states", None)
    if states is not None and hasattr(states, "async_entity_ids"):
        for entity_id in states.async_entity_ids():
            if not isinstance(entity_id, str):
                continue
            if entity_id.startswith("binary_sensor.whatsapp_"):
                suffix = entity_id.removeprefix("binary_sensor.whatsapp_")
                digits = extract_phone_digits(suffix)
                if digits.isdigit():
                    entity_numbers.append(digits)

    for idx, entry in enumerate(entries):
        title = str(getattr(entry, "title", "") or "")
        title_digits = extract_phone_digits(title)
        number = (
            title_digits
            if title_digits.isdigit()
            else (entity_numbers[idx] if idx < len(entity_numbers) else "")
        )
        accounts.append(
            {
                "entry_id": str(getattr(entry, "entry_id", "") or ""),
                "title": title,
                "number": number,
                "session_id": _entry_session_id(entry),
                "url": _entry_url(entry),
            }
        )
    return accounts


def _match_entries_for_account(
    entries: list[Any],
    account_number: str | None,
) -> list[Any]:
    if not entries:
        return []
    clean_acct = (account_number or "").strip()
    if not clean_acct:
        return entries

    acct_digits = extract_phone_digits(clean_acct)
    matched: list[Any] = []
    for entry in entries:
        data = getattr(entry, "data", {}) or {}
        candidates = (
            str(getattr(entry, "title", "") or ""),
            str(data.get("session_id") or ""),
            str(data.get("clientId") or ""),
            str(data.get("phone_number") or ""),
        )
        if any(
            (cand.strip().casefold() == clean_acct.casefold())
            or (acct_digits.isdigit() and extract_phone_digits(cand) == acct_digits)
            for cand in candidates
            if cand.strip()
        ):
            matched.append(entry)

    # Single configured WA integration (often titled "session_default" or phone) still serves
    # the user's account when matching by entity ID or manual number.
    return matched or (entries if len(entries) == 1 else [])


async def _try_runtime_api_groups(entry: Any, account_label: str | None) -> list[WhatsAppGroup]:  # noqa: ANN401
    runtime = getattr(entry, "runtime_data", None)
    if runtime is None:
        return []
    candidates = [runtime]
    for attr in ("api", "client", "_api"):
        sub = getattr(runtime, attr, None)
        if sub is not None:
            candidates.append(sub)
    for obj in candidates:
        get_groups = getattr(obj, "get_groups", None)
        if callable(get_groups):
            try:
                raw = await get_groups()
                parsed = parse_whatsapp_groups_payload(raw, account=account_label)
                if parsed:
                    return parsed
            except Exception as exc:  # pragma: no cover - defensive fallback
                _LOGGER.debug("Runtime get_groups failed: %s", type(exc).__name__)
    return []


async def async_discover_whatsapp_groups(
    hass: HomeAssistant,
    *,
    account_number: str | None = None,
    client: WhatsAppGroupDiscoveryClient | None = None,
) -> list[WhatsAppGroup]:
    """Discover participating WhatsApp `@g.us` groups associated with `account_number`."""
    account_label = (account_number or "").strip() or None
    by_jid: dict[str, WhatsAppGroup] = {}

    services = getattr(hass, "services", None)
    if (
        services is not None
        and hasattr(services, "has_service")
        and services.has_service(WHATSAPP_DOMAIN, "get_groups")
    ):
        svc_payload: dict[str, Any] = {}
        if account_label:
            svc_payload["account"] = account_label
        try:
            resp = await services.async_call(
                WHATSAPP_DOMAIN,
                "get_groups",
                svc_payload,
                blocking=True,
                return_response=True,
            )
            for grp in parse_whatsapp_groups_payload(resp, account=account_label):
                by_jid[grp.jid] = grp
        except Exception as exc:
            _LOGGER.debug("whatsapp.get_groups service call failed: %s", type(exc).__name__)

    config_entries = getattr(hass, "config_entries", None)
    entries = (
        list(config_entries.async_entries(WHATSAPP_DOMAIN))
        if config_entries is not None and hasattr(config_entries, "async_entries")
        else []
    )
    target_entries = _match_entries_for_account(entries, account_number)

    discovery_client = client
    temp_session: aiohttp.ClientSession | None = None
    if discovery_client is None:
        session: aiohttp.ClientSession | None = None
        try:
            from homeassistant.helpers.aiohttp_client import (  # type: ignore[import-not-found]
                async_get_clientsession,
            )

            session = async_get_clientsession(hass)
        except Exception:
            session = None
        if session is None:
            temp_session = aiohttp.ClientSession()
            session = temp_session
        discovery_client = WhatsAppGroupDiscoveryClient(session=session, logger=_LOGGER)

    try:
        for entry in target_entries:
            for grp in await _try_runtime_api_groups(entry, account_label):
                by_jid.setdefault(grp.jid, grp)

            url = _entry_url(entry)
            if url:
                fetched = await discovery_client.fetch_groups(
                    url,
                    api_key=_entry_api_key(entry) or None,
                    session_id=_entry_session_id(entry),
                    account=account_label,
                )
                for grp in fetched:
                    by_jid.setdefault(grp.jid, grp)
    finally:
        if temp_session is not None:
            await temp_session.close()

    return sorted(by_jid.values(), key=lambda g: (g.name.casefold(), g.jid))


async def async_detect_whatsapp_send_schema(hass: HomeAssistant) -> WhatsAppSendSchema:
    """Detect whether registered `whatsapp` services use FaserF (`target`) or v1 (`to`)."""
    services = getattr(hass, "services", None)
    if services is None or not hasattr(services, "has_service"):
        return "faserf"
    has_send = services.has_service(WHATSAPP_DOMAIN, "send_message")
    has_poll = services.has_service(WHATSAPP_DOMAIN, "send_poll")
    has_buttons = services.has_service(WHATSAPP_DOMAIN, "send_buttons")
    if has_send and not has_poll and not has_buttons:
        return "addon_v1"
    return "faserf"


__all__ = [
    "WHATSAPP_DOMAIN",
    "async_detect_whatsapp_send_schema",
    "async_discover_whatsapp_accounts",
    "async_discover_whatsapp_groups",
]
