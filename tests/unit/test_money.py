"""Unit tests for core/money.py (INV-8 integer centavos enforcement)."""

from __future__ import annotations

from decimal import Decimal

import pytest
from custom_components.grocery_hub.core.money import (
    centavos_to_pesos,
    ensure_money,
    format_cop,
    from_external_pesos,
    from_vtex_minor_units,
    multiply_money,
    parse_cop,
    pesos_to_centavos,
    sum_money,
)

pytestmark = pytest.mark.unit


def test_ensure_money_accepts_non_negative_ints() -> None:
    assert ensure_money(0) == 0
    assert ensure_money(1_250_000) == 1_250_000


@pytest.mark.parametrize("bad_value", [12.5, 0.0, True, False, "100", Decimal("100"), None])
def test_ensure_money_rejects_floats_bools_and_non_ints(bad_value: object) -> None:
    with pytest.raises(TypeError):
        ensure_money(bad_value)


def test_ensure_money_rejects_negative_by_default() -> None:
    with pytest.raises(ValueError, match="non-negative"):
        ensure_money(-1)
    assert ensure_money(-500, allow_negative=True) == -500


def test_pesos_to_centavos_rejects_float_and_bool() -> None:
    with pytest.raises(TypeError):
        pesos_to_centavos(12.50)  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        pesos_to_centavos(True)


def test_pesos_to_centavos_conversions() -> None:
    assert pesos_to_centavos(12_500) == 1_250_000
    assert pesos_to_centavos(Decimal("12500.50")) == 1_250_050
    assert pesos_to_centavos("12500.5") == 1_250_050
    assert pesos_to_centavos("0.01") == 1


def test_adapter_boundary_converters() -> None:
    assert from_vtex_minor_units(1_250_000) == 1_250_000
    assert from_external_pesos(12500.5) == 1_250_050
    assert centavos_to_pesos(1_250_050) == Decimal("12500.50")


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("$12.500", 1_250_000),
        ("$ 12.500", 1_250_000),
        ("12.500,50", 1_250_050),
        ("$1.250.000", 125_000_000),
        ("COP 8.900", 890_000),
        ("8900 COP", 890_000),
        ("12500", 1_250_000),
        ("12,500.75", 1_250_075),
        ("12,50", 1_250),
        ("12500.25", 1_250_025),
    ],
)
def test_parse_cop_formats(raw: str, expected: int) -> None:
    assert parse_cop(raw) == expected


@pytest.mark.parametrize("bad_text", ["", "COP", "abc", "$12.3456", "-$5.000", "12.500,123"])
def test_parse_cop_rejects_invalid_strings(bad_text: str) -> None:
    with pytest.raises(ValueError, match=r"price|Empty"):
        parse_cop(bad_text)


def test_parse_cop_allows_negative_when_requested() -> None:
    assert parse_cop("-$5.000", allow_negative=True) == -500_000


def test_format_cop() -> None:
    assert format_cop(1_250_000) == "$12.500"
    assert format_cop(1_250_050) == "$12.500,50"
    assert format_cop(1_250_000, show_centavos=True) == "$12.500,00"
    assert format_cop(-500_000) == "-$5.000"


def test_multiply_and_sum_money() -> None:
    assert multiply_money(520_000, 3) == 1_560_000
    assert multiply_money(520_000, Decimal("1.5")) == 780_000
    assert sum_money([520_000, 450_000]) == 970_000
    with pytest.raises(TypeError):
        multiply_money(520_000, 1.5)  # type: ignore[arg-type]
