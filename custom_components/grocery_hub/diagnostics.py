"""Diagnostics support for Grocery Hub with strict secret/PII redaction (INV-3, §14, §16)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import asdict
from datetime import datetime
from typing import TYPE_CHECKING, Any, Final

from homeassistant.components.diagnostics import async_redact_data  # type: ignore[import-not-found]

from .const import (
    CONF_GROCY_API_KEY,
    CONF_LATITUDE,
    CONF_LONGITUDE,
    CONF_MOBILE_NOTIFY_SERVICE,
    CONF_STREET,
    CONF_WHATSAPP_ACCOUNT,
    CONF_WHATSAPP_OWNER_NUMBERS,
    CONF_WHATSAPP_TARGET,
)
from .core.secrets import REDACTED_PLACEHOLDER, RedactedSecret, redact_text

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant  # type: ignore[import-not-found]

    from .const import GroceryHubConfigEntry

TO_REDACT: Final[set[str]] = {
    CONF_GROCY_API_KEY,
    CONF_WHATSAPP_TARGET,
    CONF_WHATSAPP_ACCOUNT,
    CONF_WHATSAPP_OWNER_NUMBERS,
    CONF_MOBILE_NOTIFY_SERVICE,
    CONF_STREET,
    CONF_LATITUDE,
    CONF_LONGITUDE,
    "api_key",
    "apikey",
    "authorization",
    "cookie",
    "cookies",
    "set-cookie",
    "token",
    "access_token",
    "refresh_token",
    "id_token",
    "password",
    "passwd",
    "secret",
    "email",
    "phone",
    "phone_number",
    "sender",
    "raw_sender",
    "target",
    "chat_jid",
    "group_jid",
    "remoteJid",
    "participant",
    "participantAlt",
    "clientId",
    "address",
    "address_line",
    "addressLine",
    "lat",
    "lon",
}

_LOWER_REDACT_KEYS: Final[frozenset[str]] = frozenset(k.lower() for k in TO_REDACT)


def _deep_scrub(
    value: Any,  # noqa: ANN401
    extra_secrets: Sequence[RedactedSecret],
) -> Any:  # noqa: ANN401
    """Recursively scrub secrets, PII, case-insensitive keys, and coordinates."""
    if isinstance(value, RedactedSecret):
        return REDACTED_PLACEHOLDER
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, str):
        return redact_text(value, extra_secrets=extra_secrets)
    if isinstance(value, Mapping):
        scrubbed: dict[str, Any] = {}
        for k, v in value.items():
            key_str = str(k)
            if key_str.lower() in _LOWER_REDACT_KEYS:
                scrubbed[key_str] = REDACTED_PLACEHOLDER
            else:
                scrubbed[key_str] = _deep_scrub(v, extra_secrets)
        return scrubbed
    if isinstance(value, (list, tuple)):
        return [_deep_scrub(item, extra_secrets) for item in value]
    return value


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant,  # noqa: ARG001
    entry: GroceryHubConfigEntry,
) -> dict[str, Any]:
    """Return diagnostics payload with secrets, cookies, phones, streets, and coords redacted."""
    coordinator = entry.runtime_data
    extra_secrets = coordinator.redaction_secrets() if coordinator is not None else ()

    raw_entry_data = async_redact_data(dict(entry.data), TO_REDACT)
    raw_entry_options = async_redact_data(dict(entry.options), TO_REDACT)

    coordinator_payload: dict[str, Any] = {}
    if coordinator is not None:
        coordinator_payload = {
            "enabled_merchants": list(coordinator.enabled_merchants),
            "delivery_location": coordinator.address.to_public_dict(),
            "last_update_success": coordinator.last_update_success,
            "data": async_redact_data(asdict(coordinator.data), TO_REDACT)
            if coordinator.data is not None
            else None,
            "canary_statuses": async_redact_data(coordinator.get_canary_statuses(), TO_REDACT),
            "pending_questions": async_redact_data(coordinator.pending_questions, TO_REDACT),
        }

    payload: dict[str, Any] = {
        "entry": {
            "entry_id": entry.entry_id,
            "title": entry.title,
            "version": entry.version,
            "data": raw_entry_data,
            "options": raw_entry_options,
        },
        "coordinator": coordinator_payload,
    }
    scrubbed_payload = _deep_scrub(payload, extra_secrets)
    assert isinstance(scrubbed_payload, dict)
    return scrubbed_payload
