"""Secret protection, opaque wrappers, and log/text redaction (INV-3, §16)."""

from __future__ import annotations

import hmac
import json
import logging
import os
import re
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Final
from urllib.parse import quote, quote_plus

REDACTED_PLACEHOLDER: Final[str] = "***REDACTED***"

_AUTH_HEADER_LINE_RE = re.compile(
    r"(?im)^(\s*authorization\s*:\s*)(.+)$"
)
_COOKIE_HEADER_LINE_RE = re.compile(
    r"(?im)^(\s*(?:cookie|set-cookie|x-api-key|x-vtex-api-appkey|x-vtex-api-apptoken)\s*:\s*)(.+)$"
)
_JSON_SECRET_KV_RE = re.compile(
    r'(?i)("(?:authorization|cookie|set-cookie|password|passwd|secret|access_token|'
    r'refresh_token|id_token|api_key|apikey|x-vtex-api-appkey|x-vtex-api-apptoken|'
    r'vtexidclientautcookie[^"]*)"\s*:\s*)"((?:\\.|[^"\\])*)"'
)
_JSON_SECRET_LIST_RE = re.compile(
    r'(?i)("(?:authorization|cookie|set-cookie)"\s*:\s*\[)([^\]]*)(\])'
)
_VTEX_COOKIE_TOKEN_RE = re.compile(
    r"(?i)\b(VtexIdclientAutCookie[A-Za-z0-9_-]*|JSESSIONID|PHPSESSID|_vtex_session)="
    r"([^;\s\"'&]+)"
)
_URL_TOKEN_PARAM_RE = re.compile(
    r"(?i)([?&](?:token|access_token|refresh_token|id_token|auth|auth_token|api_key|"
    r"apikey|key|secret|password|passwd|session|session_id|sessionid|sig|signature|code)=)"
    r"(?!\.\.\.|<[^>]+>|\[[A-Z_]+REDACTED\]|\*\*\*REDACTED\*\*\*)([^&#\s\"'`>)]+)"
)
_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_INTL_PHONE_RE = re.compile(
    r"(?<!\d)\+\d{1,3}[\s.-]?\(?\d{1,4}\)?[\s.-]?\d{3,4}[\s.-]?\d{3,4}(?!\d)"
)
_CO_PHONE_RE = re.compile(
    r"(?<!\d)(?:3\d{2}|60\d)[\s.-]?\d{3}[\s.-]?\d{4}(?!\d)"
)
_JSON_ADDRESS_KV_RE = re.compile(
    r'(?i)("(?:street|address|addressLine|address_line|complement|receiverName|'
    r'receiver_name|formattedAddress)"\s*:\s*")'
    r'(?!\.\.\.|<[^>]+>|[^"]*\.\.\."|\[ADDRESS_REDACTED\]"|\*\*\*REDACTED\*\*\*")'
    r'((?:\\.|[^"\\])*)"'
)
_CO_STREET_RE = re.compile(
    r"(?i)\b(?:Calle|Cll?\.?|Carrera|Cra\.?|Kr\.?|Avenida|Av\.?|Diagonal|Diag\.?|"
    r"Transversal|Tv\.?|Circular|Cir\.?)\s+\d{1,3}[A-Za-z]?"
    r"(?:\s*(?:bis|sur|norte|este|oeste))?"
    r"\s*(?:#|No\.?|N°|n[uú]mero)?\s*\d{1,3}[A-Za-z]?\s*[-\u2013]\s*\d{1,4}"
    r"(?:\s*(?:Apto\.?|Apartamento|Casa|Int\.?|Interior|Torre|Piso|Of\.?|Local)\s*[A-Za-z0-9-]+)*"
)
_CARD_GROUPED_RE = re.compile(r"(?<!\d)\d{4}(?:[\s-]\d{4}){3}(?!\d)")
_CARD_DIGITS_RE = re.compile(
    r"(?<!\d)("
    r"4\d{12}(?:\d{3}|\d{6})?|"  # Visa 13, 16, 19
    r"(?:5[1-5]\d{14}|2(?:22[1-9]|2[3-9]\d|[3-6]\d{2}|7[01]\d|720)\d{12})|"  # Mastercard 16
    r"3[47]\d{13}|"  # Amex 15
    r"3(?:0[0-5]|[68]\d)\d{11,13}|"  # Diners 14-16
    r"6(?:011|5\d{2}|4[4-9]\d)\d{12,15}|"  # Discover 16-19
    r"(?:352[89]|35[3-8]\d)\d{12,15}|"  # JCB 16-19
    r"62\d{14,17}"  # UnionPay 16-19
    r")(?!\d)"
)
_PRODUCT_CODE_CONTEXT_RE = re.compile(
    r"(?i)(?:ean|barcode|gtin|sku|itemId|productId|refId)\s*[\"':=]\s*[\"']?$"
)
_URL_VERSION_CONTEXT_RE = re.compile(r"(?i)[?&](?:v|ver|version|ts|t|cb)=$")


class RedactedSecret:
    """Opaque secret wrapper that never reveals its value via str(), repr(), or format()."""

    __slots__ = ("_value",)

    def __init__(self, value: str) -> None:
        if not isinstance(value, str):
            raise TypeError(f"RedactedSecret expects str, got {type(value).__name__}")
        self._value = value

    def reveal(self) -> str:
        """Return the underlying secret string for authorized boundary use only."""
        return self._value

    def __repr__(self) -> str:
        return f"<RedactedSecret {REDACTED_PLACEHOLDER}>"

    def __str__(self) -> str:
        return REDACTED_PLACEHOLDER

    def __format__(self, format_spec: str) -> str:
        return REDACTED_PLACEHOLDER

    def __bool__(self) -> bool:
        return bool(self._value)

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, RedactedSecret):
            return NotImplemented
        return hmac.compare_digest(self._value, other._value)

    __hash__ = None  # type: ignore[assignment]


class SecretsLoader:
    """Loads secret files programmatically from $GROCERY_SECRETS_DIR as RedactedSecrets."""

    def __init__(self, secrets_dir: Path) -> None:
        self._secrets_dir = secrets_dir

    @classmethod
    def from_env(cls, env_var: str = "GROCERY_SECRETS_DIR") -> SecretsLoader:
        """Create a SecretsLoader pointing to $GROCERY_SECRETS_DIR (or cwd fallback)."""
        raw_dir = os.environ.get(env_var, "").strip()
        return cls(Path(raw_dir) if raw_dir else Path.cwd())

    @property
    def secrets_dir(self) -> Path:
        """Return the configured secrets directory path."""
        return self._secrets_dir

    def load_secret_lines(
        self,
        filename: str,
        *,
        missing_ok: bool = False,
    ) -> tuple[RedactedSecret, ...]:
        """Load non-empty lines from a secret file wrapped in RedactedSecret."""
        path = self._secrets_dir / filename
        if not path.exists():
            if missing_ok:
                return ()
            raise FileNotFoundError(f"Secret file not found: {filename}")

        lines = path.read_text(encoding="utf-8").splitlines()
        return tuple(
            RedactedSecret(line.strip())
            for line in lines
            if line.strip() and not line.lstrip().startswith("#")
        )

    def load_kv(
        self,
        filename: str,
        *,
        missing_ok: bool = False,
    ) -> dict[str, RedactedSecret]:
        """Load KEY=VALUE, KEY: VALUE, or JSON-object secrets as RedactedSecrets."""
        path = self._secrets_dir / filename
        if not path.exists():
            if missing_ok:
                return {}
            raise FileNotFoundError(f"Secret file not found: {filename}")

        raw = path.read_text(encoding="utf-8").strip()
        if not raw:
            return {}

        if raw.startswith("{"):
            parsed = json.loads(raw)
            if not isinstance(parsed, Mapping):
                raise ValueError(f"Expected JSON object in secret file {filename}")
            return {
                str(k): RedactedSecret(str(v))
                for k, v in parsed.items()
                if v is not None and str(v) != ""
            }

        result: dict[str, RedactedSecret] = {}
        for line in raw.splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            if "=" in stripped:
                key, val = stripped.split("=", 1)
            elif ":" in stripped:
                key, val = stripped.split(":", 1)
            else:
                continue
            key_clean = key.strip()
            val_clean = val.strip()
            if key_clean and val_clean:
                result[key_clean] = RedactedSecret(val_clean)
        return result

    def load_tokens_for_scrubbing(
        self,
        filenames: Sequence[str] = ("login",),
    ) -> tuple[RedactedSecret, ...]:
        """Collect secret lines and credential tokens for scrubbing without ever printing them."""
        tokens: list[str] = []
        seen: set[str] = set()

        def _add(candidate: str) -> None:
            cleaned = candidate.strip()
            if len(cleaned) >= 4 and cleaned not in seen:
                seen.add(cleaned)
                tokens.append(cleaned)

        for filename in filenames:
            for secret_line in self.load_secret_lines(filename, missing_ok=True):
                raw_line = secret_line.reveal()
                _add(raw_line)
                if raw_line.startswith("{"):
                    try:
                        parsed = json.loads(raw_line)
                        if isinstance(parsed, Mapping):
                            for v in parsed.values():
                                if isinstance(v, str):
                                    _add(v)
                    except json.JSONDecodeError:
                        pass
                for part in re.split(r"[\s:=,|;]+", raw_line):
                    if part and part.lower() not in {
                        "user",
                        "username",
                        "email",
                        "pass",
                        "password",
                        "login",
                        "merchant",
                        "token",
                    }:
                        _add(part)

        return tuple(RedactedSecret(t) for t in tokens)


def _passes_luhn(digits: str) -> bool:
    """Return True if a digit string passes the Luhn checksum."""
    total = 0
    reverse_digits = digits[::-1]
    for idx, ch in enumerate(reverse_digits):
        n = ord(ch) - ord("0")
        if idx % 2 == 1:
            n *= 2
            if n > 9:
                n -= 9
        total += n
    return total % 10 == 0


def _redact_card_match(match: re.Match[str], full_text: str) -> str:
    """Redact card-like digit runs that pass Luhn, avoiding product codes and URL versions."""
    digits = match.group(1)
    prefix = full_text[max(0, match.start() - 32) : match.start()]
    if _URL_VERSION_CONTEXT_RE.search(prefix):
        return digits
    if len(digits) == 13 and _PRODUCT_CODE_CONTEXT_RE.search(prefix):
        return digits
    if _passes_luhn(digits):
        return "[CARD_REDACTED]"
    return digits


def redact_text(
    text: str,
    extra_secrets: Iterable[str | RedactedSecret] = (),
) -> str:
    """Scrub credentials, headers, tokens, emails, phones, street addresses, and card numbers."""
    if not text:
        return text

    result = text

    # 1. Exact secret values (longest first) plus URL-encoded forms.
    secret_variants: set[str] = set()
    for item in extra_secrets:
        raw = item.reveal() if isinstance(item, RedactedSecret) else item
        if isinstance(raw, str) and len(raw) >= 4:
            secret_variants.add(raw)
            secret_variants.add(quote(raw, safe=""))
            secret_variants.add(quote_plus(raw))

    for secret in sorted(secret_variants, key=len, reverse=True):
        if len(secret) >= 4 and secret in result:
            result = result.replace(secret, REDACTED_PLACEHOLDER)

    # 2. Sensitive HTTP headers and JSON fields.
    result = _AUTH_HEADER_LINE_RE.sub(rf"\1{REDACTED_PLACEHOLDER}", result)
    result = _COOKIE_HEADER_LINE_RE.sub(rf"\1{REDACTED_PLACEHOLDER}", result)
    result = _JSON_SECRET_KV_RE.sub(rf'\1"{REDACTED_PLACEHOLDER}"', result)
    result = _JSON_SECRET_LIST_RE.sub(rf'\1"{REDACTED_PLACEHOLDER}"\3', result)
    result = _VTEX_COOKIE_TOKEN_RE.sub(rf"\1={REDACTED_PLACEHOLDER}", result)
    result = _URL_TOKEN_PARAM_RE.sub(r"\1[TOKEN_REDACTED]", result)

    # 3. PII: emails, phones, street addresses (postal codes preserved), card numbers.
    result = _EMAIL_RE.sub("[EMAIL_REDACTED]", result)
    result = _INTL_PHONE_RE.sub("[PHONE_REDACTED]", result)
    result = _CO_PHONE_RE.sub("[PHONE_REDACTED]", result)
    result = _JSON_ADDRESS_KV_RE.sub(r'\1"[ADDRESS_REDACTED]"', result)
    result = _CO_STREET_RE.sub("[ADDRESS_REDACTED]", result)
    result = _CARD_GROUPED_RE.sub("[CARD_REDACTED]", result)
    result = _CARD_DIGITS_RE.sub(lambda m: _redact_card_match(m, result), result)

    return result


def _scrub_arg(arg: object, extra_secrets: tuple[RedactedSecret, ...]) -> object:
    """Recursively redact log formatting arguments."""
    if isinstance(arg, RedactedSecret):
        return REDACTED_PLACEHOLDER
    if isinstance(arg, str):
        return redact_text(arg, extra_secrets)
    if isinstance(arg, Mapping):
        return {k: _scrub_arg(v, extra_secrets) for k, v in arg.items()}
    if isinstance(arg, tuple):
        return tuple(_scrub_arg(v, extra_secrets) for v in arg)
    if isinstance(arg, list):
        return [_scrub_arg(v, extra_secrets) for v in arg]
    return arg


def _scrub_record_args(
    args: tuple[object, ...] | Mapping[str, object],
    extra_secrets: tuple[RedactedSecret, ...],
) -> tuple[object, ...] | dict[str, object]:
    """Redact LogRecord args while preserving tuple/dict structure for mypy."""
    if isinstance(args, Mapping):
        return {str(k): _scrub_arg(v, extra_secrets) for k, v in args.items()}
    return tuple(_scrub_arg(v, extra_secrets) for v in args)


class RedactingLogFilter(logging.Filter):
    """Logging filter that scrubs secrets and PII from all log records (INV-3)."""

    def __init__(
        self,
        extra_secrets: Iterable[str | RedactedSecret] = (),
        name: str = "",
    ) -> None:
        super().__init__(name=name)
        self._extra_secrets: tuple[RedactedSecret, ...] = tuple(
            s if isinstance(s, RedactedSecret) else RedactedSecret(s)
            for s in extra_secrets
        )

    def update_secrets(self, extra_secrets: Iterable[str | RedactedSecret]) -> None:
        """Replace tracked secret tokens for runtime redaction."""
        self._extra_secrets = tuple(
            s if isinstance(s, RedactedSecret) else RedactedSecret(s)
            for s in extra_secrets
        )

    def filter(self, record: logging.LogRecord) -> bool:
        """Redact formatted message, arguments, and cached exception text in place."""
        try:
            formatted = record.getMessage()
        except Exception:
            if isinstance(record.msg, str):
                record.msg = redact_text(record.msg, self._extra_secrets)
            else:
                record.msg = _scrub_arg(record.msg, self._extra_secrets)
            if record.args:
                record.args = _scrub_record_args(record.args, self._extra_secrets)
        else:
            record.msg = redact_text(formatted, self._extra_secrets)
            record.args = None

        if record.exc_text:
            record.exc_text = redact_text(record.exc_text, self._extra_secrets)

        return True
