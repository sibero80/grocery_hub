"""Pure-Python WhatsApp group discovery, JID normalization, and parsing (NFR-3)."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final

from .secrets import RedactedSecret, RedactingLogFilter, redact_text

if TYPE_CHECKING:
    import aiohttp

_LOGGER = logging.getLogger(__name__)
if not any(isinstance(f, RedactingLogFilter) for f in _LOGGER.filters):
    _LOGGER.addFilter(RedactingLogFilter())

GROUP_JID_SUFFIX: Final[str] = "@g.us"
USER_JID_SUFFIX: Final[str] = "@s.whatsapp.net"
LID_JID_SUFFIX: Final[str] = "@lid"
_SPLIT_OWNERS_RE: Final[re.Pattern[str]] = re.compile(r"[,;\n\r]+")


@dataclass(frozen=True, slots=True)
class WhatsAppGroup:
    """Normalized metadata for a participating WhatsApp group."""

    jid: str
    name: str
    participants_count: int | None = None
    account: str | None = None
    owner: str | None = None


def extract_phone_digits(identifier: str) -> str:
    """Extract canonical phone/JID localpart digits (stripping device suffix)."""
    local = identifier.split("@", 1)[0].split(":", 1)[0]
    digits = "".join(ch for ch in local if ch.isdigit())
    return digits or " ".join(local.strip().lower().split())


def is_group_jid(target: str) -> bool:
    """Return True when target identifies a WhatsApp group JID (`@g.us`)."""
    return target.strip().lower().endswith(GROUP_JID_SUFFIX)


def normalize_whatsapp_jid(target: str) -> str:
    """Normalize a WhatsApp target (phone number, group JID, or user JID)."""
    clean = target.strip()
    if not clean:
        return ""
    if "@" in clean:
        local, domain = clean.split("@", 1)
        return f"{local.strip()}@{domain.strip().lower()}"
    digits = "".join(ch for ch in clean if ch.isdigit())
    return f"{digits}{USER_JID_SUFFIX}" if digits else clean


def parse_owner_numbers(raw: str | Sequence[str] | None) -> tuple[str, ...]:
    """Parse comma/newline-separated phone numbers or JIDs into deduplicated tokens."""
    if raw is None:
        return ()
    parts: list[str]
    if isinstance(raw, str):
        parts = [p.strip() for p in _SPLIT_OWNERS_RE.split(raw) if p.strip()]
    else:
        parts = [str(p).strip() for p in raw if str(p).strip()]
    deduped: list[str] = []
    seen: set[str] = set()
    for part in parts:
        norm = extract_phone_digits(part)
        if norm and norm not in seen:
            seen.add(norm)
            deduped.append(part)
    return tuple(deduped)


def _coerce_group_entry(raw: object, *, account: str | None = None) -> WhatsAppGroup | None:
    if not isinstance(raw, Mapping):
        return None
    raw_jid = raw.get("id") or raw.get("jid") or raw.get("groupId") or raw.get("remoteJid")
    if not isinstance(raw_jid, str):
        return None
    jid = normalize_whatsapp_jid(raw_jid)
    if not is_group_jid(jid):
        return None

    raw_name = (
        raw.get("subject")
        or raw.get("name")
        or raw.get("groupName")
        or raw.get("title")
        or raw.get("pushName")
    )
    name = str(raw_name).strip() if isinstance(raw_name, str) and raw_name.strip() else jid

    participants_count: int | None = None
    raw_count = raw.get("participantsCount") or raw.get("participants_count") or raw.get("size")
    if isinstance(raw_count, int) and not isinstance(raw_count, bool):
        participants_count = raw_count
    elif isinstance(raw.get("participants"), Sequence) and not isinstance(
        raw.get("participants"), str | bytes
    ):
        participants_count = len(raw["participants"])

    raw_owner = raw.get("owner")
    owner = str(raw_owner).strip() if isinstance(raw_owner, str) and raw_owner.strip() else None
    return WhatsAppGroup(
        jid=jid,
        name=name,
        participants_count=participants_count,
        account=account,
        owner=owner,
    )


def parse_whatsapp_groups_payload(
    payload: Any,  # noqa: ANN401
    *,
    account: str | None = None,
) -> list[WhatsAppGroup]:
    """Parse `/groups` or `/chats` JSON payloads into deduplicated, sorted WhatsAppGroups."""
    entries: list[object] = []
    if isinstance(payload, list):
        entries = payload
    elif isinstance(payload, Mapping):
        for key in ("groups", "data", "chats", "results"):
            sub = payload.get(key)
            if isinstance(sub, list):
                entries.extend(sub)

    by_jid: dict[str, WhatsAppGroup] = {}
    for item in entries:
        group = _coerce_group_entry(item, account=account)
        if group is None:
            continue
        existing = by_jid.get(group.jid)
        if existing is None or (
            existing.name == existing.jid and group.name != group.jid
        ):
            by_jid[group.jid] = group

    return sorted(by_jid.values(), key=lambda g: (g.name.casefold(), g.jid))


def parse_group_owner_lids(payload: Any) -> list[str]:  # noqa: ANN401
    """Extract normalized group owner/superadmin JIDs/LIDs from `/groups/info` JSON."""
    if not isinstance(payload, Mapping):
        return []
    candidates: list[str] = []
    for key in ("owner", "ownerPn"):
        raw = payload.get(key)
        if isinstance(raw, str) and raw.strip():
            candidates.append(normalize_whatsapp_jid(raw))

    participants = payload.get("participants")
    if isinstance(participants, Sequence) and not isinstance(participants, str | bytes):
        for part in participants:
            if not isinstance(part, Mapping):
                continue
            admin = str(part.get("admin") or "").strip().lower()
            if admin == "superadmin":
                for p_key in ("id", "phoneNumber", "lid", "jid"):
                    raw_p = part.get(p_key)
                    if isinstance(raw_p, str) and raw_p.strip():
                        candidates.append(normalize_whatsapp_jid(raw_p))

    deduped: list[str] = []
    seen: set[str] = set()
    for cand in candidates:
        digits = extract_phone_digits(cand)
        if digits and digits not in seen:
            seen.add(digits)
            deduped.append(cand)
    return deduped


def _urllib_get_json(
    url: str,
    headers: dict[str, str],
    timeout_s: float,
) -> tuple[int, str]:
    if not url.startswith(("http://", "https://")):
        raise ValueError("Unsupported URL scheme")
    req = urllib.request.Request(url, headers=headers, method="GET")  # noqa: S310
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:  # noqa: S310
            return int(resp.status), resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        return int(exc.code), exc.read().decode("utf-8", errors="replace")


class WhatsAppGroupDiscoveryClient:
    """Async REST client to fetch participating WhatsApp groups from HA WhatsApp addon."""

    def __init__(
        self,
        session: aiohttp.ClientSession | None = None,
        *,
        logger: logging.Logger | None = None,
    ) -> None:
        self._session = session
        self._logger = logger or _LOGGER

    async def _http_get(
        self,
        url: str,
        *,
        headers: dict[str, str],
        params: dict[str, str],
        timeout_s: float,
    ) -> tuple[int, str]:
        if self._session is not None:
            import aiohttp

            timeout = aiohttp.ClientTimeout(total=timeout_s)
            async with self._session.get(
                url,
                headers=headers,
                params=params,
                timeout=timeout,
            ) as resp:
                return int(resp.status), await resp.text()
        full_url = f"{url}?{urllib.parse.urlencode(params)}"
        return await asyncio.to_thread(_urllib_get_json, full_url, headers, timeout_s)

    async def fetch_groups(
        self,
        base_url: str,
        *,
        api_key: str | RedactedSecret | None = None,
        session_id: str = "default",
        account: str | None = None,
        timeout_s: float = 8.0,
    ) -> list[WhatsAppGroup]:
        """Fetch participating `@g.us` groups from `/groups` (with `/chats` fallback)."""
        clean_url = base_url.strip().rstrip("/")
        if not clean_url.startswith(("http://", "https://")):
            return []

        secret_obj: RedactedSecret | None
        if isinstance(api_key, RedactedSecret):
            secret_obj = api_key
        elif isinstance(api_key, str) and api_key.strip():
            secret_obj = RedactedSecret(api_key.strip())
        else:
            secret_obj = None

        extra_secrets: tuple[RedactedSecret, ...] = (secret_obj,) if secret_obj else ()
        headers: dict[str, str] = {"Accept": "application/json"}
        if secret_obj is not None:
            headers["X-Auth-Token"] = secret_obj.reveal()

        params = {"session_id": session_id.strip() or "default"}
        for endpoint in ("/groups", "/chats"):
            url = f"{clean_url}{endpoint}"
            try:
                status, raw_text = await self._http_get(
                    url,
                    headers=headers,
                    params=params,
                    timeout_s=timeout_s,
                )
                if status == 404:
                    continue
                if status >= 400:
                    self._logger.warning(
                        "WhatsApp group discovery %s returned HTTP %d",
                        endpoint,
                        status,
                    )
                    return []
                payload = json.loads(raw_text) if raw_text.strip() else []
                return parse_whatsapp_groups_payload(payload, account=account)
            except (OSError, TimeoutError, ValueError) as exc:
                self._logger.warning(
                    "WhatsApp group discovery %s failed: %s",
                    endpoint,
                    redact_text(str(exc) or type(exc).__name__, extra_secrets=extra_secrets),
                )
                if endpoint == "/chats":
                    return []
        return []

    async def fetch_group_owner_lids(
        self,
        base_url: str,
        group_jid: str,
        *,
        api_key: str | RedactedSecret | None = None,
        session_id: str = "default",
        timeout_s: float = 8.0,
    ) -> list[str]:
        """Fetch owner/superadmin JIDs/LIDs for `group_jid` via FaserF `/groups/info`."""
        clean_url = base_url.strip().rstrip("/")
        norm_jid = normalize_whatsapp_jid(group_jid)
        if not clean_url.startswith(("http://", "https://")) or not is_group_jid(norm_jid):
            return []

        secret_obj: RedactedSecret | None
        if isinstance(api_key, RedactedSecret):
            secret_obj = api_key
        elif isinstance(api_key, str) and api_key.strip():
            secret_obj = RedactedSecret(api_key.strip())
        else:
            secret_obj = None

        extra_secrets: tuple[RedactedSecret, ...] = (secret_obj,) if secret_obj else ()
        headers: dict[str, str] = {"Accept": "application/json"}
        if secret_obj is not None:
            headers["X-Auth-Token"] = secret_obj.reveal()

        params = {
            "jid": norm_jid,
            "session_id": session_id.strip() or "default",
        }
        url = f"{clean_url}/groups/info"
        try:
            status, raw_text = await self._http_get(
                url,
                headers=headers,
                params=params,
                timeout_s=timeout_s,
            )
            if status >= 400:
                self._logger.warning(
                    "WhatsApp /groups/info returned HTTP %d",
                    status,
                )
                return []
            payload = json.loads(raw_text) if raw_text.strip() else {}
            return parse_group_owner_lids(payload)
        except (OSError, TimeoutError, ValueError) as exc:
            self._logger.warning(
                "WhatsApp /groups/info failed: %s",
                redact_text(str(exc) or type(exc).__name__, extra_secrets=extra_secrets),
            )
            return []


__all__ = [
    "GROUP_JID_SUFFIX",
    "LID_JID_SUFFIX",
    "USER_JID_SUFFIX",
    "WhatsAppGroup",
    "WhatsAppGroupDiscoveryClient",
    "extract_phone_digits",
    "is_group_jid",
    "normalize_whatsapp_jid",
    "parse_group_owner_lids",
    "parse_owner_numbers",
    "parse_whatsapp_groups_payload",
]
