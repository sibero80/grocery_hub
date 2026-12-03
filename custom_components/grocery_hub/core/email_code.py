"""Owner-delegated email access-key retrieval through an owner-run n8n workflow (ADR-005).

Éxito's VTEX ID has the password provider disabled on this account: the only way in
is the six-digit "access key" VTEX emails to the account address. This module asks a
small n8n workflow (Gmail label ``EXITO``) for the key that arrived after a given
instant, so :class:`~.adapters.vtex.VtexAdapter` can finish the login over plain HTTP.

INV-5 note: this is not challenge solving. The owner authorizes the handoff, owns
both ends (their mailbox, their n8n) and is the only party who can configure it.
No captcha, WAF or fingerprint evasion happens here, the password never leaves the
adapter, and every login attempt still passes through ``LoginAttemptGuard``. When
no provider is configured the adapter keeps escalating the OTP to the owner.
"""

from __future__ import annotations

import ipaddress
import logging
import os
import re
import secrets
from collections import deque
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Final, Protocol, runtime_checkable
from urllib.parse import urlparse

import aiohttp

from .errors import Unavailable
from .http_client import post_json_oneshot
from .secrets import RedactedSecret

_LOGGER = logging.getLogger(__name__)

_ACCESS_KEY_RE: Final[re.Pattern[str]] = re.compile(r"^[0-9]{4,8}$")
_PRIVATE_IP_NETWORKS: Final[tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...]] = (
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("fc00::/7"),
)
_LOCAL_HOST_SUFFIXES: Final[tuple[str, ...]] = (".local", ".lan", ".home.arpa")


def _is_loopback_host(host: str) -> bool:
    cleaned = host.rstrip(".").lower()
    if cleaned in {"localhost", "127.0.0.1", "::1"} or cleaned.endswith(".localhost"):
        return True
    try:
        return ipaddress.ip_address(cleaned).is_loopback
    except ValueError:
        return False


def _is_local_or_private_host(host: str) -> bool:
    cleaned = host.rstrip(".").lower()
    if _is_loopback_host(cleaned):
        return True
    try:
        ip = ipaddress.ip_address(cleaned)
    except ValueError:
        if "." not in cleaned and ":" not in cleaned:
            return True
        return cleaned.endswith(_LOCAL_HOST_SUFFIXES)
    return any(ip in net for net in _PRIVATE_IP_NETWORKS)

# Bound the consumed-message memory: an HA instance runs for months, and every
# login adds one ID. 64 is far more than a few OTP mails can cover.
MAX_SEEN_MESSAGE_IDS: Final[int] = 64

DEFAULT_WEBHOOK_TIMEOUT_S: Final[float] = 90.0
DEFAULT_EMAIL_WAIT_S: Final[float] = 60.0
MIN_EMAIL_WAIT_S: Final[float] = 5.0
MAX_EMAIL_WAIT_S: Final[float] = 110.0

ENV_WEBHOOK_URL: Final[str] = "GROCERY_EXITO_CODE_WEBHOOK"
ENV_WEBHOOK_TOKEN: Final[str] = "GROCERY_EXITO_CODE_WEBHOOK_TOKEN"  # noqa: S105 - env var name
ENV_LOGIN: Final[str] = "GROCERY_EXITO_ACCESS_KEY_LOGIN"

# (url, headers, json payload, total timeout) -> (status, decoded JSON body)
WebhookTransport = Callable[
    [str, Mapping[str, str], Mapping[str, Any], float],
    Awaitable[tuple[int, Mapping[str, Any]]],
]


@runtime_checkable
class AccessKeyCodeProvider(Protocol):
    """Source of the one-time email access key for a merchant login (INV-5)."""

    async def fetch_code(
        self,
        *,
        merchant_id: str,
        login: str,
        since: datetime,
        timeout_s: float,
    ) -> str | None:
        """Return the access key emailed at/after ``since``, or None on timeout."""
        ...


async def _aiohttp_transport(
    url: str,
    headers: Mapping[str, str],
    payload: Mapping[str, Any],
    timeout_s: float,
) -> tuple[int, Mapping[str, Any]]:
    """POST the handoff request to n8n with a hard total timeout."""
    return await post_json_oneshot(
        url,
        headers=headers,
        json_body=payload,
        timeout_s=timeout_s,
    )


@dataclass(frozen=True, slots=True)
class N8nCodeProvider:
    """Fetch the VTEX email access key from the owner's n8n Gmail workflow."""

    url: str
    token: RedactedSecret | None = None
    timeout_s: float = DEFAULT_WEBHOOK_TIMEOUT_S
    transport: WebhookTransport | None = field(default=None, repr=False, compare=False)
    on_seen_change: Callable[[], None] | None = field(default=None, repr=False, compare=False)
    _seen_message_ids: set[str] = field(default_factory=set, init=False, repr=False, compare=False)
    _seen_message_order: deque[str] = field(
        default_factory=deque, init=False, repr=False, compare=False
    )

    def __post_init__(self) -> None:
        parsed = urlparse(self.url)
        scheme = parsed.scheme.lower()
        hostname = parsed.hostname or ""
        if scheme not in ("http", "https") or not hostname:
            raise ValueError("N8nCodeProvider.url must be an http(s) URL")
        if scheme == "http" and not _is_local_or_private_host(hostname):
            raise ValueError(
                "N8nCodeProvider plain http:// URL is only allowed for loopback, "
                "private, or local hosts; use https:// for public hosts"
            )
        if self.token is None and not _is_loopback_host(hostname):
            _LOGGER.warning(
                "N8nCodeProvider configured without webhook token for non-loopback host %s",
                hostname,
            )
        if self.timeout_s <= MIN_EMAIL_WAIT_S:
            raise ValueError(
                f"N8nCodeProvider.timeout_s must exceed {MIN_EMAIL_WAIT_S}s "
                "(it is the HTTP budget, not the wait)"
            )

    def _notify_seen_change(self) -> None:
        callback = self.on_seen_change
        if callback is None:
            return
        try:
            callback()
        except Exception as exc:  # pragma: no cover - persistence must never break login
            _LOGGER.debug("Seen message ID hook failed: %s", type(exc).__name__)

    def _remember_message_id(self, message_id: str, *, notify: bool = True) -> None:
        """Record a consumed mail ID, evicting the oldest once the cap is reached."""
        if message_id in self._seen_message_ids:
            return
        self._seen_message_ids.add(message_id)
        self._seen_message_order.append(message_id)
        while len(self._seen_message_order) > MAX_SEEN_MESSAGE_IDS:
            self._seen_message_ids.discard(self._seen_message_order.popleft())
        if notify:
            self._notify_seen_change()

    def export_seen_message_ids(self) -> list[str]:
        """Return bounded consumed message IDs in oldest-to-newest order."""
        return list(self._seen_message_order)

    def restore_seen_message_ids(self, ids: object) -> None:
        """Rehydrate consumed message IDs from storage, ignoring malformed entries."""
        if not isinstance(ids, Sequence) or isinstance(ids, str | bytes):
            return
        for raw_id in ids:
            if isinstance(raw_id, str):
                cleaned = raw_id.strip()
                if cleaned:
                    self._remember_message_id(cleaned, notify=False)

    async def fetch_code(
        self,
        *,
        merchant_id: str,
        login: str,
        since: datetime,
        timeout_s: float = DEFAULT_EMAIL_WAIT_S,
    ) -> str | None:
        """Ask the workflow for the newest access key received after ``since``.

        Returns ``None`` when no labelled email arrived inside the wait window, so
        the caller can escalate instead of guessing. Raises :class:`Unavailable`
        when the handoff itself is broken (unreachable, HTTP error, malformed reply).
        """
        if not login.strip():
            raise ValueError("login email is required for the access-key handoff")
        wait_s = min(max(timeout_s, MIN_EMAIL_WAIT_S), MAX_EMAIL_WAIT_S)
        if wait_s >= self.timeout_s:
            wait_s = max(MIN_EMAIL_WAIT_S, self.timeout_s - 10.0)

        request_id = secrets.token_hex(8)
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        if self.token is not None:
            headers["X-Grocery-Hub-Token"] = self.token.reveal()
        payload = {
            "request_id": request_id,
            "merchant": merchant_id,
            "login": login.strip(),
            "since": since.astimezone(UTC).isoformat().replace("+00:00", "Z"),
            "timeout_s": wait_s,
        }

        transport = self.transport or _aiohttp_transport
        try:
            status, body = await transport(self.url, headers, payload, self.timeout_s)
        except (TimeoutError, aiohttp.ClientError) as exc:
            raise Unavailable(
                f"n8n access-key handoff unreachable: {type(exc).__name__}",
                merchant_id=merchant_id,
                detail="access_key_webhook_unreachable",
            ) from exc
        except OSError as exc:
            raise Unavailable(
                f"n8n access-key handoff unreachable: {type(exc).__name__}",
                merchant_id=merchant_id,
                detail="access_key_webhook_unreachable",
            ) from exc

        if status in (401, 403):
            # Do not echo the configured token: the owner rotates it in n8n and HA.
            raise Unavailable(
                "n8n access-key handoff rejected the webhook token "
                f"(HTTP {status}); update code_webhook_token",
                merchant_id=merchant_id,
                detail="access_key_webhook_auth",
            )
        if status != 200:
            raise Unavailable(
                f"n8n access-key handoff answered HTTP {status}",
                merchant_id=merchant_id,
                detail="access_key_webhook_http",
            )

        state = str(body.get("status") or "").strip().lower()
        if state == "timeout":
            _LOGGER.info(
                "Access-key handoff for %s timed out (request %s)",
                merchant_id,
                request_id,
            )
            return None
        if state != "ok":
            # A missing/unknown status is a broken workflow, not a quiet timeout.
            raise Unavailable(
                "n8n access-key handoff returned unexpected status "
                f"{state or 'missing'!r}",
                merchant_id=merchant_id,
                detail="access_key_webhook_status",
            )

        source = body.get("source")
        message_id = (
            str(source.get("message_id") or "").strip()
            if isinstance(source, Mapping)
            else ""
        )
        if message_id and message_id in self._seen_message_ids:
            # A replayed mail means the workflow matched an email that was already
            # spent (its code is invalid now). Raise instead of returning None: the
            # adapter treats None as "no mail arrived" and burns an INV-5 attempt,
            # which would lock the merchant on what is really a handoff misconfig.
            _LOGGER.warning(
                "Access-key handoff for %s returned stale already-consumed message (request %s)",
                merchant_id,
                request_id,
            )
            raise Unavailable(
                "n8n access-key handoff returned an already-consumed email; "
                "check the workflow's label and time filter",
                merchant_id=merchant_id,
                detail="access_key_webhook_stale",
            )

        raw_code = body.get("code")
        code = raw_code.strip() if isinstance(raw_code, str) else ""
        if not _ACCESS_KEY_RE.match(code):
            raise Unavailable(
                "n8n access-key handoff returned a malformed code",
                merchant_id=merchant_id,
                detail="access_key_webhook_bad_code",
            )
        if message_id:
            self._remember_message_id(message_id)
        _LOGGER.info(
            "Access-key handoff for %s delivered a code (request %s)", merchant_id, request_id
        )
        return code


def _plain(value: str | RedactedSecret | None) -> str:
    if value is None:
        return ""
    return (value.reveal() if isinstance(value, RedactedSecret) else str(value)).strip()


def provider_from_config(
    values: Mapping[str, str | RedactedSecret],
) -> N8nCodeProvider | None:
    """Build a provider from the merchant secret file (``exito.json`` in HA)."""
    url = _plain(values.get("code_webhook_url") or values.get("access_key_webhook_url"))
    if not url:
        return None
    token = _plain(values.get("code_webhook_token") or values.get("access_key_webhook_token"))
    try:
        return N8nCodeProvider(url=url, token=RedactedSecret(token) if token else None)
    except ValueError as exc:
        _LOGGER.warning("Ignoring code_webhook_url from exito.json: %s", exc)
        return None


def provider_from_env() -> N8nCodeProvider | None:
    """Build a provider from env vars, or None when the owner has not opted in."""
    url = os.environ.get(ENV_WEBHOOK_URL, "").strip()
    if not url:
        return None
    token = os.environ.get(ENV_WEBHOOK_TOKEN, "").strip()
    try:
        return N8nCodeProvider(
            url=url,
            token=RedactedSecret(token) if token else None,
        )
    except ValueError as exc:
        _LOGGER.warning("Ignoring %s: %s", ENV_WEBHOOK_URL, exc)
        return None
