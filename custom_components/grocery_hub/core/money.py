"""Integer-centavos COP money utilities (INV-8)."""

from __future__ import annotations

import re
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Iterable

# INV-8: Money is stored as integer centavos (COP x 100).
type Money = int

_CENTAVOS_PER_PESO = Decimal("100")
_TWO_PLACES = Decimal("0.01")
_COP_PREFIX_RE = re.compile(r"^\s*(?:COP\s*\$?|\$\s*)", re.IGNORECASE)
_COP_SUFFIX_RE = re.compile(r"\s*COP\s*$", re.IGNORECASE)


def ensure_money(
    value: object,
    *,
    allow_negative: bool = False,
    field_name: str = "amount",
) -> Money:
    """Validate that a monetary value is a strict integer (rejecting float and bool)."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(
            f"{field_name} must be integer centavos (Money), got {type(value).__name__}"
        )
    if not allow_negative and value < 0:
        raise ValueError(f"{field_name} must be non-negative, got {value}")
    return value


def from_vtex_minor_units(minor_units: object, *, field_name: str = "minor_units") -> Money:
    """Validate a VTEX checkout minor-unit integer (already COP x 100)."""
    return ensure_money(minor_units, field_name=field_name)


def pesos_to_centavos(
    pesos: int | Decimal | str,
    *,
    allow_negative: bool = False,
) -> Money:
    """Convert COP pesos (int, Decimal, or numeric string) into integer centavos.

    Rejects float and bool inputs per INV-8 so float precision bugs never propagate.
    """
    if isinstance(pesos, (bool, float)):
        raise TypeError(
            f"pesos_to_centavos rejects {type(pesos).__name__}; pass int, Decimal, or str"
        )
    if isinstance(pesos, int):
        centavos = pesos * 100
        return ensure_money(centavos, allow_negative=allow_negative, field_name="pesos")

    if isinstance(pesos, str):
        stripped = pesos.strip()
        if not stripped:
            raise ValueError("Cannot convert empty string to centavos")
        try:
            dec = Decimal(stripped)
        except InvalidOperation as exc:
            raise ValueError(f"Invalid peso decimal string: {pesos!r}") from exc
    elif isinstance(pesos, Decimal):
        dec = pesos
    else:
        raise TypeError(f"Unsupported type for pesos_to_centavos: {type(pesos).__name__}")

    if not dec.is_finite():
        raise ValueError(f"Non-finite peso amount: {pesos!r}")

    quantized = dec.quantize(_TWO_PLACES, rounding=ROUND_HALF_UP)
    centavos = int(quantized * _CENTAVOS_PER_PESO)
    return ensure_money(centavos, allow_negative=allow_negative, field_name="pesos")


def from_external_pesos(
    value: int | float | Decimal | str,
    *,
    allow_negative: bool = False,
) -> Money:
    """Normalize an external adapter peso value (including JSON floats) at the boundary."""
    if isinstance(value, bool):
        raise TypeError("from_external_pesos rejects bool")
    if isinstance(value, float):
        return pesos_to_centavos(str(value), allow_negative=allow_negative)
    return pesos_to_centavos(value, allow_negative=allow_negative)


def centavos_to_pesos(amount: Money) -> Decimal:
    """Convert integer centavos to exact Decimal COP pesos."""
    checked = ensure_money(amount, allow_negative=True, field_name="amount")
    return (Decimal(checked) / _CENTAVOS_PER_PESO).quantize(_TWO_PLACES)


def parse_cop(text: str, *, allow_negative: bool = False) -> Money:
    """Parse Colombian peso strings like '$12.500', '12.500,50', or 'COP 8.900' to centavos."""
    if not isinstance(text, str):
        raise TypeError(f"parse_cop expects str, got {type(text).__name__}")

    cleaned = text.strip()
    if not cleaned:
        raise ValueError(f"Empty COP price string: {text!r}")

    sign = 1
    if cleaned[0] in ("+", "-"):
        if cleaned[0] == "-":
            if not allow_negative:
                raise ValueError(f"Negative COP price not allowed: {text!r}")
            sign = -1
        cleaned = cleaned[1:].strip()

    cleaned = _COP_PREFIX_RE.sub("", cleaned)
    cleaned = _COP_SUFFIX_RE.sub("", cleaned).strip()
    if not cleaned:
        raise ValueError(f"Empty COP price string: {text!r}")

    if cleaned[0] in ("+", "-"):
        if cleaned[0] == "-":
            if not allow_negative:
                raise ValueError(f"Negative COP price not allowed: {text!r}")
            sign *= -1
        cleaned = cleaned[1:].strip()

    # Reject unexpected internal whitespace before checking numeric characters
    cleaned = cleaned.replace(" ", "")
    if not cleaned or not all(ch.isdigit() or ch in ".," for ch in cleaned):
        raise ValueError(f"Unrecognized COP price format: {text!r}")

    integer_part: str
    frac_part = ""

    has_dot = "." in cleaned
    has_comma = "," in cleaned

    if has_dot and has_comma:
        last_dot = cleaned.rfind(".")
        last_comma = cleaned.rfind(",")
        if last_comma > last_dot:
            # es-CO: 12.500,50
            integer_part, frac_part = cleaned[:last_comma], cleaned[last_comma + 1 :]
            if "," in integer_part or not _is_valid_thousands(integer_part, sep="."):
                raise ValueError(f"Malformed es-CO price string: {text!r}")
        else:
            # US style: 12,500.50
            integer_part, frac_part = cleaned[:last_dot], cleaned[last_dot + 1 :]
            if "." in integer_part or not _is_valid_thousands(integer_part, sep=","):
                raise ValueError(f"Malformed price string: {text!r}")
    elif has_comma:
        parts = cleaned.split(",")
        if (
            len(parts) == 2
            and 1 <= len(parts[1]) <= 2
            and parts[0].isdigit()
            and parts[1].isdigit()
        ):
            integer_part, frac_part = parts[0], parts[1]
        elif _is_valid_thousands(cleaned, sep=","):
            integer_part = cleaned.replace(",", "")
        else:
            raise ValueError(f"Malformed comma price string: {text!r}")
    elif has_dot:
        parts = cleaned.split(".")
        if (
            len(parts) == 2
            and 1 <= len(parts[1]) <= 2
            and parts[0].isdigit()
            and parts[1].isdigit()
        ):
            integer_part, frac_part = parts[0], parts[1]
        elif _is_valid_thousands(cleaned, sep="."):
            integer_part = cleaned.replace(".", "")
        else:
            raise ValueError(f"Malformed dot price string: {text!r}")
    else:
        if not cleaned.isdigit():
            raise ValueError(f"Malformed integer price string: {text!r}")
        integer_part = cleaned

    integer_digits = integer_part.replace(".", "").replace(",", "")
    if not integer_digits.isdigit():
        raise ValueError(f"Malformed integer part in price string: {text!r}")
    if frac_part and (not frac_part.isdigit() or len(frac_part) > 2):
        raise ValueError(f"Invalid fractional centavos in price string: {text!r}")

    normalized = f"{integer_digits}.{frac_part.ljust(2, '0')}" if frac_part else integer_digits
    centavos = pesos_to_centavos(normalized, allow_negative=allow_negative) * sign
    return ensure_money(centavos, allow_negative=allow_negative, field_name="parsed_cop")


def _is_valid_thousands(value: str, *, sep: str) -> bool:
    """Return True if value is digits or valid 3-digit thousands groups with sep."""
    if sep not in value:
        return value.isdigit()
    groups = value.split(sep)
    if not groups[0] or not groups[0].isdigit() or len(groups[0]) > 3:
        return False
    return all(len(g) == 3 and g.isdigit() for g in groups[1:])


def format_cop(amount: Money, *, show_centavos: bool | None = None) -> str:
    """Format integer centavos in Colombian style (e.g. '$12.500' or '$12.500,50')."""
    checked = ensure_money(amount, allow_negative=True, field_name="amount")
    sign = "-" if checked < 0 else ""
    abs_val = abs(checked)
    pesos, centavos = divmod(abs_val, 100)
    pesos_grouped = f"{pesos:,}".replace(",", ".")
    include_dec = (centavos != 0) if show_centavos is None else show_centavos
    if include_dec:
        return f"{sign}${pesos_grouped},{centavos:02d}"
    return f"{sign}${pesos_grouped}"


def multiply_money(unit_price: Money, qty: int | Decimal) -> Money:
    """Multiply a Money unit price by an int or Decimal quantity without floats."""
    checked_price = ensure_money(unit_price, allow_negative=True, field_name="unit_price")
    if isinstance(qty, (bool, float)):
        raise TypeError(f"qty must be int or Decimal, got {type(qty).__name__}")
    if isinstance(qty, int):
        return ensure_money(checked_price * qty, allow_negative=True, field_name="line_total")
    if isinstance(qty, Decimal):
        if not qty.is_finite():
            raise ValueError(f"Non-finite quantity: {qty!r}")
        result = (Decimal(checked_price) * qty).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
        return ensure_money(int(result), allow_negative=True, field_name="line_total")
    raise TypeError(f"qty must be int or Decimal, got {type(qty).__name__}")


def sum_money(amounts: Iterable[Money], *, allow_negative: bool = False) -> Money:
    """Sum an iterable of Money values after validating each element."""
    total = 0
    for idx, amount in enumerate(amounts):
        total += ensure_money(amount, allow_negative=allow_negative, field_name=f"amounts[{idx}]")
    return ensure_money(total, allow_negative=allow_negative, field_name="total")
