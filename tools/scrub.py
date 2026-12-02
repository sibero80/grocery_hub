"""HAR, JSON, and text scrubber for Grocery Hub fixtures and research samples (INV-3, §16)."""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any, Final

from custom_components.grocery_hub.core.secrets import (
    REDACTED_PLACEHOLDER,
    RedactedSecret,
    SecretsLoader,
    redact_text,
)

SENSITIVE_HEADER_NAMES: Final[frozenset[str]] = frozenset(
    {
        "authorization",
        "proxy-authorization",
        "cookie",
        "set-cookie",
        "x-api-key",
        "x-auth-token",
        "x-vtex-api-appkey",
        "x-vtex-api-apptoken",
    }
)

SENSITIVE_PARAM_NAMES: Final[frozenset[str]] = frozenset(
    {
        "token",
        "access_token",
        "refresh_token",
        "id_token",
        "auth",
        "auth_token",
        "api_key",
        "apikey",
        "key",
        "secret",
        "password",
        "passwd",
        "session",
        "session_id",
        "sessionid",
        "sig",
        "signature",
        "code",
    }
)

SENSITIVE_JSON_KEYS: Final[frozenset[str]] = (
    SENSITIVE_HEADER_NAMES
    | frozenset(
        {
            "token",
            "access_token",
            "refresh_token",
            "id_token",
            "auth_token",
            "api_key",
            "apikey",
            "secret",
            "password",
            "passwd",
            "session_id",
            "sessionid",
            "cookies",
            "card_number",
            "cardnumber",
            "pan",
            "cvv",
            "cvc",
        }
    )
)

PRODUCT_ID_JSON_KEYS: Final[frozenset[str]] = frozenset(
    {
        "ean",
        "barcode",
        "gtin",
        "sku",
        "itemid",
        "productid",
        "refid",
        "referenceid",
    }
)

ADDRESS_JSON_KEYS: Final[frozenset[str]] = frozenset(
    {
        "street",
        "address",
        "addressline",
        "address_line",
        "complement",
        "receivername",
        "receiver_name",
        "formattedaddress",
    }
)

EMAIL_JSON_KEYS: Final[frozenset[str]] = frozenset({"email", "mail", "user_email"})
PHONE_JSON_KEYS: Final[frozenset[str]] = frozenset(
    {"phone", "telephone", "cellphone", "mobile", "telefono", "celular"}
)
PRESERVED_LOCATION_KEYS: Final[frozenset[str]] = frozenset(
    {"postalcode", "postal_code", "zipcode", "zip"}
)


def scrub_text(
    text: str,
    extra_secrets: Iterable[str | RedactedSecret] = (),
) -> str:
    """Scrub secrets, headers, tokens, and PII from plain text."""
    return redact_text(text, extra_secrets)


def _scrub_har_nv_pair(
    item: Mapping[str, Any],
    *,
    kind: str,
    extra_secrets: tuple[RedactedSecret, ...],
) -> dict[str, Any]:
    """Scrub HAR name/value pairs for headers, cookies, queryString, or postData.params."""
    result: dict[str, Any] = {}
    name_raw = str(item.get("name", ""))
    name_lower = name_raw.strip().lower()

    for k, v in item.items():
        if k == "value":
            if kind == "cookies" or (kind == "headers" and name_lower in SENSITIVE_HEADER_NAMES):
                result[k] = REDACTED_PLACEHOLDER
            elif kind == "query" and name_lower in SENSITIVE_PARAM_NAMES:
                result[k] = "[TOKEN_REDACTED]"
            elif kind == "params" and name_lower in SENSITIVE_JSON_KEYS:
                result[k] = REDACTED_PLACEHOLDER
            elif kind == "params" and name_lower in ADDRESS_JSON_KEYS:
                result[k] = "[ADDRESS_REDACTED]"
            elif kind == "params" and name_lower in EMAIL_JSON_KEYS:
                result[k] = "[EMAIL_REDACTED]"
            elif kind == "params" and name_lower in PHONE_JSON_KEYS:
                result[k] = "[PHONE_REDACTED]"
            else:
                result[k] = scrub_json_data(v, extra_secrets)
        else:
            result[k] = scrub_json_data(v, extra_secrets)
    return result


def _scrub_extra_secrets_only(
    value: Any,  # noqa: ANN401
    secrets_tuple: tuple[RedactedSecret, ...],
) -> Any:  # noqa: ANN401
    """Scrub only explicit secret strings from preserved fields like postalCode or EAN."""
    if isinstance(value, str):
        result = value
        for secret in sorted((s.reveal() for s in secrets_tuple), key=len, reverse=True):
            if len(secret) >= 4 and secret in result:
                result = result.replace(secret, REDACTED_PLACEHOLDER)
        return result
    if isinstance(value, list):
        return [_scrub_extra_secrets_only(item, secrets_tuple) for item in value]
    if isinstance(value, Mapping):
        return {
            str(k): _scrub_extra_secrets_only(v, secrets_tuple)
            for k, v in value.items()
        }
    return value


def scrub_json_data(
    data: Any,  # noqa: ANN401
    extra_secrets: Iterable[str | RedactedSecret] = (),
) -> Any:  # noqa: ANN401
    """Recursively scrub parsed JSON/HAR data while preserving postal codes and product IDs."""
    secrets_tuple = tuple(
        s if isinstance(s, RedactedSecret) else RedactedSecret(s) for s in extra_secrets
    )

    if isinstance(data, str):
        return redact_text(data, secrets_tuple)

    if isinstance(data, list):
        return [scrub_json_data(item, secrets_tuple) for item in data]

    if isinstance(data, Mapping):
        scrubbed: dict[str, Any] = {}
        for raw_key, value in data.items():
            key_str = str(raw_key)
            key_lower = key_str.strip().lower()

            if key_lower in PRESERVED_LOCATION_KEYS or key_lower in PRODUCT_ID_JSON_KEYS:
                # Preserve postal codes (§16) and product IDs (EAN/SKU), still scrubbing secrets.
                scrubbed[key_str] = _scrub_extra_secrets_only(value, secrets_tuple)
                continue

            if key_lower == "headers" and isinstance(value, list):
                scrubbed[key_str] = [
                    _scrub_har_nv_pair(item, kind="headers", extra_secrets=secrets_tuple)
                    if isinstance(item, Mapping)
                    else scrub_json_data(item, secrets_tuple)
                    for item in value
                ]
                continue

            if key_lower == "cookies" and isinstance(value, list):
                scrubbed[key_str] = [
                    _scrub_har_nv_pair(item, kind="cookies", extra_secrets=secrets_tuple)
                    if isinstance(item, Mapping)
                    else scrub_json_data(item, secrets_tuple)
                    for item in value
                ]
                continue

            if key_lower == "querystring" and isinstance(value, list):
                scrubbed[key_str] = [
                    _scrub_har_nv_pair(item, kind="query", extra_secrets=secrets_tuple)
                    if isinstance(item, Mapping)
                    else scrub_json_data(item, secrets_tuple)
                    for item in value
                ]
                continue

            if key_lower == "params" and isinstance(value, list):
                scrubbed[key_str] = [
                    _scrub_har_nv_pair(item, kind="params", extra_secrets=secrets_tuple)
                    if isinstance(item, Mapping)
                    else scrub_json_data(item, secrets_tuple)
                    for item in value
                ]
                continue

            if key_lower in SENSITIVE_JSON_KEYS or key_lower.startswith("vtexidclientautcookie"):
                if isinstance(value, list):
                    scrubbed[key_str] = [REDACTED_PLACEHOLDER for _ in value]
                elif value is not None:
                    scrubbed[key_str] = REDACTED_PLACEHOLDER
                else:
                    scrubbed[key_str] = None
                continue

            if key_lower in ADDRESS_JSON_KEYS and isinstance(value, str):
                scrubbed[key_str] = "[ADDRESS_REDACTED]"
                continue

            if key_lower in EMAIL_JSON_KEYS and isinstance(value, str):
                scrubbed[key_str] = "[EMAIL_REDACTED]"
                continue

            if key_lower in PHONE_JSON_KEYS and isinstance(value, str):
                scrubbed[key_str] = "[PHONE_REDACTED]"
                continue

            if key_lower == "text" and isinstance(value, str):
                stripped = value.lstrip()
                if stripped.startswith(("{", "[")):
                    try:
                        nested = json.loads(value)
                        scrubbed_nested = scrub_json_data(nested, secrets_tuple)
                        scrubbed[key_str] = json.dumps(scrubbed_nested, ensure_ascii=False)
                        continue
                    except json.JSONDecodeError:
                        pass
                scrubbed[key_str] = redact_text(value, secrets_tuple)
                continue

            scrubbed[key_str] = scrub_json_data(value, secrets_tuple)
        return scrubbed

    return data


def scrub_content(
    raw: str,
    extra_secrets: Iterable[str | RedactedSecret] = (),
    *,
    is_json: bool | None = None,
) -> str:
    """Scrub JSON/HAR or plain text content."""
    stripped = raw.lstrip()
    try_json = is_json if is_json is not None else stripped.startswith(("{", "["))
    if try_json:
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            return scrub_text(raw, extra_secrets)
        scrubbed = scrub_json_data(parsed, extra_secrets)
        return json.dumps(scrubbed, indent=2, ensure_ascii=False) + "\n"
    return scrub_text(raw, extra_secrets)


def load_secrets_for_scrubbing(
    *,
    secrets_files: Sequence[Path] = (),
    secrets_dir: Path | None = None,
) -> tuple[RedactedSecret, ...]:
    """Programmatically load secret tokens for scrubbing without ever printing them."""
    collected: list[RedactedSecret] = []
    seen: set[str] = set()

    def _extend(items: Iterable[RedactedSecret]) -> None:
        for secret in items:
            raw = secret.reveal()
            if raw not in seen:
                seen.add(raw)
                collected.append(secret)

    for path in secrets_files:
        loader = SecretsLoader(path.parent)
        _extend(loader.load_tokens_for_scrubbing((path.name,)))

    if secrets_dir is not None:
        loader = SecretsLoader(secrets_dir)
        _extend(loader.load_tokens_for_scrubbing(("login",)))
    else:
        env_dir = os.environ.get("GROCERY_SECRETS_DIR", "").strip()
        if env_dir:
            loader = SecretsLoader(Path(env_dir))
            _extend(loader.load_tokens_for_scrubbing(("login",)))

    return tuple(collected)


def is_clean(
    raw: str,
    extra_secrets: Iterable[str | RedactedSecret] = (),
    *,
    is_json: bool | None = None,
) -> bool:
    """Return True if scrubbing raw produces no further redactions."""
    secrets_tuple = tuple(
        s if isinstance(s, RedactedSecret) else RedactedSecret(s) for s in extra_secrets
    )
    stripped = raw.lstrip()
    try_json = is_json if is_json is not None else stripped.startswith(("{", "["))
    if try_json:
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            return scrub_text(raw, secrets_tuple) == raw
        return bool(scrub_json_data(parsed, secrets_tuple) == parsed)
    return scrub_text(raw, secrets_tuple) == raw


def scrub_file(
    input_path: Path,
    output_path: Path | None = None,
    *,
    extra_secrets: Iterable[str | RedactedSecret] = (),
    in_place: bool = False,
) -> str:
    """Scrub a HAR, JSON, or text file and optionally write it to disk."""
    raw = input_path.read_text(encoding="utf-8")
    is_json = input_path.suffix.lower() in {".json", ".har"}
    scrubbed = scrub_content(raw, extra_secrets, is_json=is_json)

    target = input_path if in_place else output_path
    if target is not None:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(scrubbed, encoding="utf-8")
    return scrubbed


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Scrub secrets, cookies, tokens, and PII from HAR/JSON/text files (INV-3)."
    )
    parser.add_argument(
        "input",
        help="Input file path, or '-' to read from stdin.",
    )
    parser.add_argument(
        "-o",
        "--output",
        type=Path,
        default=None,
        help="Output file path (defaults to stdout unless --in-place is set).",
    )
    parser.add_argument(
        "--in-place",
        action="store_true",
        help="Overwrite the input file with scrubbed output.",
    )
    parser.add_argument(
        "--secrets-file",
        action="append",
        type=Path,
        default=[],
        help="Path to a secrets file whose credential lines/tokens will be scrubbed.",
    )
    parser.add_argument(
        "--secrets-dir",
        type=Path,
        default=None,
        help="Directory containing 'login' secrets file (defaults to $GROCERY_SECRETS_DIR).",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="Check whether input is already clean; exit 1 if scrubbing changes anything.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point for tools.scrub."""
    parser = _build_parser()
    args = parser.parse_args(argv)

    if args.in_place and args.input == "-":
        parser.error("--in-place cannot be used with stdin '-'")
    if args.in_place and args.output is not None:
        parser.error("--in-place and --output are mutually exclusive")

    extra_secrets = load_secrets_for_scrubbing(
        secrets_files=args.secrets_file,
        secrets_dir=args.secrets_dir,
    )

    if args.input == "-":
        raw = sys.stdin.read()
        is_json = None
        if args.check:
            return 0 if is_clean(raw, extra_secrets, is_json=is_json) else 1
        scrubbed = scrub_content(raw, extra_secrets, is_json=is_json)
        if args.output is not None:
            args.output.parent.mkdir(parents=True, exist_ok=True)
            args.output.write_text(scrubbed, encoding="utf-8")
        else:
            sys.stdout.write(scrubbed)
        return 0

    input_path = Path(args.input)
    if input_path.is_dir():
        if not args.check:
            parser.error("Directory input is only supported with --check")
        dirty_paths: list[str] = []
        for candidate in sorted(input_path.rglob("*")):
            if (
                not candidate.is_file()
                or "__pycache__" in candidate.parts
                or candidate.suffix.lower() not in {".json", ".har", ".txt", ".md"}
            ):
                continue
            raw = candidate.read_text(encoding="utf-8")
            is_json = candidate.suffix.lower() in {".json", ".har"}
            if not is_clean(raw, extra_secrets, is_json=is_json):
                dirty_paths.append(str(candidate))
        if dirty_paths:
            sys.stderr.write(
                f"Unscrubbed content detected in {len(dirty_paths)} file(s): "
                f"{', '.join(dirty_paths)}\n"
            )
            return 1
        return 0

    raw = input_path.read_text(encoding="utf-8")
    is_json = input_path.suffix.lower() in {".json", ".har"}

    if args.check:
        return 0 if is_clean(raw, extra_secrets, is_json=is_json) else 1

    scrubbed = scrub_file(
        input_path,
        output_path=args.output,
        extra_secrets=extra_secrets,
        in_place=args.in_place,
    )
    if not args.in_place and args.output is None:
        sys.stdout.write(scrubbed)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
