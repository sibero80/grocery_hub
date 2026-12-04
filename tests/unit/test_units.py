"""Unit tests for core/units.py using 260 real-world Spanish grocery titles."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import pytest
from custom_components.grocery_hub.core.models import Offer
from custom_components.grocery_hub.core.units import (
    PackSpec,
    extract_attributes,
    extract_dimensions,
    format_offer_price,
    format_unit_price,
    is_total_pack_measure,
    normalize_offer,
    normalize_unit_price,
    parse_pack,
    parse_pack_optional,
    tokenize_product,
)

pytestmark = pytest.mark.unit

REPO_ROOT = Path(__file__).resolve().parents[2]
D1_TITLES_PATH = REPO_ROOT / "research/d1/samples/titles.json"
EURO_TITLES_PATH = REPO_ROOT / "research/euro/samples/titles.json"
VAQUITA_TITLES_PATH = REPO_ROOT / "research/vaquita/samples/titles.json"


def _load_all_sample_records() -> list[tuple[str, str, int | None]]:
    """Load (merchant, title, price_pesos_or_None) from all WP0 sample title files."""
    records: list[tuple[str, str, int | None]] = []

    d1_items = json.loads(D1_TITLES_PATH.read_text(encoding="utf-8"))
    for item in d1_items:
        records.append(("d1", str(item["name"]), int(item["price_cop"])))

    euro_data = json.loads(EURO_TITLES_PATH.read_text(encoding="utf-8"))
    for item in euro_data["titles"]:
        records.append(("euro", str(item["title"]), int(item["price_cop_pesos"])))

    vaquita_data = json.loads(VAQUITA_TITLES_PATH.read_text(encoding="utf-8"))
    for title in vaquita_data["titles"]:
        records.append(("vaquita", str(title), None))

    return records


@pytest.mark.parametrize(
    ("raw", "expected_qty", "expected_unit", "expected_count", "expected_base", "expected_norm"),
    [
        ("500g", 500.0, "g", 1, 5.0, "100g"),
        ("3000GR", 3000.0, "g", 1, 30.0, "100g"),
        ("1.5 L", 1.5, "l", 1, 1.5, "L"),
        ("1,5L", 1.5, "l", 1, 1.5, "L"),
        ("1,5 L", 1.5, "l", 1, 1.5, "L"),
        ("6x1L", 1.0, "l", 6, 6.0, "L"),
        ("6 x 900 ml", 900.0, "ml", 6, 5.4, "L"),
        ("6 und x 1000 ml", 1000.0, "ml", 6, 6.0, "L"),
        ("x6", 1.0, "und", 6, 6.0, "unit"),
        ("x 12", 1.0, "und", 12, 12.0, "unit"),
        ("X 12 UND", 1.0, "und", 12, 12.0, "unit"),
        ("pqt x 4", 1.0, "pqt", 4, 4.0, "unit"),
        ("2 paquetes", 1.0, "pqt", 2, 2.0, "unit"),
        ("pack x 3", 1.0, "pack", 3, 3.0, "unit"),
        ("500 cc", 500.0, "ml", 1, 0.5, "L"),
        ("250 cm3", 250.0, "ml", 1, 0.25, "L"),
        ("ARROZ CASTELLANO  x 5LB", 5.0, "lb", 1, 25.0, "100g"),
        ("ARROZ EURO  x  5 LIBRAS", 5.0, "lb", 1, 25.0, "100g"),
        ("Mantequilla 16 oz", 16.0, "oz", 1, 4.5359237, "100g"),
        ("Arroz Integral Diana 1.000 G", 1000.0, "g", 1, 10.0, "100g"),
        ("Aceite Vegetal Imatá 3.000 Ml", 3000.0, "ml", 1, 3.0, "L"),
        ("Solomito De Res Peso Aprox 2.3KG", 2.3, "kg", 1, 23.0, "100g"),
        ("Leche Alpina Deslactosada Bolsa x 1100ml x 6 Unidades", 1100.0, "ml", 6, 6.6, "L"),
        ("Bebida Energizante Red Bull Energy Lata x 250ml x 4 Unidades", 250.0, "ml", 4, 1.0, "L"),
        ("Leche Saborizada Alpin Pack X3 185 Ml", 185.0, "ml", 3, 0.555, "L"),
        ("Leche Alqueria 1000Ml Deslactosada Facil Sixpack", 1000.0, "ml", 6, 6.0, "L"),
        ("LECHE DESLACTOSADA ALQUERIA P4LL5*1000ML", 1000.0, "ml", 5, 5.0, "L"),
        ("Ponky 33G 4Un Leche Vainilla", 33.0, "g", 4, 1.32, "100g"),
        ("Chocolatina Jet 12G 12Un Leche Calcio", 12.0, "g", 12, 1.44, "100g"),
        ("Detergente Líquido Bonaropa 3 Litros", 3.0, "l", 1, 3.0, "L"),
        ("Menudencia Fina Paulandia Bandeja Kilo", 1.0, "kg", 1, 10.0, "100g"),
        ("Arandano Bandeja Unidad", 1.0, "und", 1, 1.0, "unit"),
        ("Dispensador de Aceite Red Flag X1 U", 1.0, "und", 1, 1.0, "unit"),
        ("Limpiador De Pisos Aromax 3 Acciones x 1000ml", 1000.0, "ml", 1, 1.0, "L"),
        ("Esparcible Vegetal 4 en 1 Don Olio 250 G", 250.0, "g", 1, 2.5, "100g"),
        ("Leche en Polvo Deslactosada Latti X 350 Gr", 350.0, "g", 1, 3.5, "100g"),
    ],
)
def test_parse_pack_tricky_spanish_cases(
    raw: str,
    expected_qty: float,
    expected_unit: str,
    expected_count: int,
    expected_base: float,
    expected_norm: str,
) -> None:
    spec = parse_pack(raw)
    assert isinstance(spec, PackSpec)
    assert spec.qty == pytest.approx(expected_qty)
    assert spec.unit == expected_unit
    assert spec.count == expected_count
    assert spec.base_amount == pytest.approx(expected_base)
    assert spec.norm_unit == expected_norm
    assert spec.raw_text


def test_parse_pack_optional_returns_none_when_absent() -> None:
    assert parse_pack_optional("Banano") is None
    assert parse_pack_optional("   ") is None
    fallback = parse_pack("Banano")
    assert fallback == PackSpec(
        qty=1.0,
        unit="und",
        count=1,
        base_amount=1.0,
        norm_unit="unit",
        raw_text="Banano",
    )


def test_normalize_unit_price_exact_integer_centavos_inv8() -> None:
    # 3.750 COP = 375_000 centavos for 900 ml => 375_000 / 0.9 = 416_666.666... -> 416_667
    unit_price, norm_unit = normalize_unit_price(375_000, "900 ml")
    assert type(unit_price) is int
    assert unit_price == 416_667
    assert norm_unit == "L"

    # 1.990 COP = 199_000 centavos for 500 g => 199_000 / 5 = 39_800 per 100g
    rice_unit_price, rice_norm = normalize_unit_price(199_000, "Arroz Diana 500 G")
    assert type(rice_unit_price) is int
    assert rice_unit_price == 39_800
    assert rice_norm == "100g"

    # 6 x 900 ml = 5.4 L at 21.600 COP (2_160_000 centavos) => 400_000 centavos / L
    pack_unit_price, pack_norm = normalize_unit_price(2_160_000, "6 x 900 ml")
    assert type(pack_unit_price) is int
    assert pack_unit_price == 400_000
    assert pack_norm == "L"

    # Custom lb_grams support (avoirdupois vs Colombian 500g)
    col_lb_price, _ = normalize_unit_price(1_000_000, "1 lb")
    us_lb_price, _ = normalize_unit_price(1_000_000, "1 lb", lb_grams=Decimal("453.59237"))
    assert col_lb_price == 200_000
    assert us_lb_price > col_lb_price


def test_normalize_unit_price_rejects_float_and_bool_inv8() -> None:
    with pytest.raises(TypeError, match="integer centavos"):
        normalize_unit_price(3750.0, "900 ml")  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="integer centavos"):
        normalize_unit_price(True, "900 ml")


def test_normalize_offer_populates_pack_and_unit_price() -> None:
    now = datetime.now(tz=UTC)
    offer = Offer(
        merchant_id="euro",
        sku="21891",
        name="LECHE UHT DESLACTOSADA EUROMAX x 900ML",
        brand="Euromax",
        price=359_000,
        observed_at=now,
    )
    normalized = normalize_offer(offer)
    assert normalized.pack_qty == pytest.approx(900.0)
    assert normalized.pack_unit == "ml"
    assert normalized.norm_unit == "L"
    assert type(normalized.unit_price_norm) is int
    assert normalized.unit_price_norm == 398_889


def test_real_world_titles_across_d1_euro_vaquita() -> None:
    records = _load_all_sample_records()
    assert len(records) >= 250  # 77 + 60 + 123 = 260 real-world titles

    d1_count = sum(1 for m, _, _ in records if m == "d1")
    euro_count = sum(1 for m, _, _ in records if m == "euro")
    vaquita_count = sum(1 for m, _, _ in records if m == "vaquita")
    assert d1_count == 77
    assert euro_count == 60
    assert vaquita_count == 123

    for merchant, title, price_pesos in records:
        spec = parse_pack(title)
        assert spec.qty > 0, f"{merchant}: {title}"
        assert spec.count >= 1, f"{merchant}: {title}"
        assert spec.base_amount > 0, f"{merchant}: {title}"
        assert spec.norm_unit in {"100g", "L", "m", "unit"}, f"{merchant}: {title}"

        sample_centavos = (price_pesos * 100) if (price_pesos and price_pesos > 0) else 500_000
        unit_price, norm_unit = normalize_unit_price(sample_centavos, spec)
        assert type(unit_price) is int
        assert unit_price >= 0
        assert norm_unit == spec.norm_unit

        tokens = tokenize_product(title)
        assert tokens.normalized_text


def test_real_world_specific_titles_normalize_accurately() -> None:
    # Verify representative D1 / Euro / Vaquita tricky cases explicitly
    assert parse_pack("Arroz Integral Diana 1.000 G").base_amount == pytest.approx(10.0)
    assert parse_pack("Aceite Vegetal Imatá 3.000 Ml").base_amount == pytest.approx(3.0)
    assert parse_pack("Leche en Polvo Entera Latti 1000 Grs").norm_unit == "100g"
    assert parse_pack("ARROZ DONA PEPA  x 3000GR").base_amount == pytest.approx(30.0)
    assert parse_pack("ARROZ ROA  x 5LB").base_amount == pytest.approx(25.0)
    assert parse_pack(
        "Leche Alpina Deslactosada Bolsa x 1100ml x 6 Unidades"
    ).base_amount == pytest.approx(6.6)
    assert parse_pack(
        "Leche Alqueria 1000Ml Deslactosada Facil Sixpack"
    ).base_amount == pytest.approx(6.0)


def test_extract_attributes_and_tokenize_product() -> None:
    attrs_milk = extract_attributes("Leche Alquería Deslactosada Semidescremada 0% Grasa Light")
    assert {"deslactosada", "semidescremada", "sin_grasa", "light"} <= attrs_milk

    attrs_oil = extract_attributes("Aceite Oliva Extravir Castell D F 500 Ml")
    assert "extra_virgen" in attrs_oil
    assert "oliva" in attrs_oil

    attrs_bread = extract_attributes("Pan Integral Tajado Sin Azúcar")
    assert {"integral", "tajado", "sin_azucar"} <= attrs_bread

    toks = tokenize_product(
        "LECHE DESLACTOSADA ALQUERIA BOLS *1000ML",
        brand="Alquería",
    )
    assert toks.brand_tokens == ("alqueria",)
    assert "bolsa" in toks.packaging
    assert "deslactosada" in toks.attributes
    assert "leche" in toks.core_tokens
    assert "alqueria" not in toks.core_tokens
    assert toks.pack is not None
    assert toks.pack.base_amount == pytest.approx(1.0)


@pytest.mark.parametrize(
    ("raw", "expected_qty", "expected_unit", "expected_count", "expected_base", "expected_norm"),
    [
        # Bulk-pack total-measure disambiguation (keywords + >40_000 g/ml sanity cap)
        ("Arroz Paca 11,35 Kg x25 Unds", 11.35, "kg", 1, 113.5, "100g"),
        ("Arroz Roa Paca 25 Unds x 11,35 Kg", 11.35, "kg", 1, 113.5, "100g"),
        ("Frijol Fardo 10 Kg x 10 Bolsas", 10.0, "kg", 1, 100.0, "100g"),
        ("Papa Arroba 12,5 Kg x 25 Unds", 12.5, "kg", 1, 125.0, "100g"),
        ("Azucar Total 5 Kg x 5 Bolsas", 5.0, "kg", 1, 50.0, "100g"),
        ("Aceite Bidon 20L x 3 Unds", 20.0, "l", 1, 20.0, "L"),
        # Normal multi-packs still multiply
        ("Leche 1.3L x 6unds", 1.3, "l", 6, 7.8, "L"),
        ("Agua Cristal Paca 600ml x 24 Unds", 600.0, "ml", 24, 14.4, "L"),
        ("Crema Dental Colgate Total 75ml x 3 Unds", 75.0, "ml", 3, 0.225, "L"),
        # Expanded Colombian piece-container tokens & egg-carton shorthands
        ("Papel Higienico Familia 4 Rollos", 1.0, "rollo", 4, 4.0, "unit"),
        ("Servilletero 1 Rollo", 1.0, "rollo", 1, 1.0, "unit"),
        ("Huevos Kikes 12 Huevos", 1.0, "huevo", 12, 12.0, "unit"),
        ("Aromatica Hindu 20 Sobres", 1.0, "sobre", 20, 20.0, "unit"),
        ("Bolsas Basura 10 Bolsas", 1.0, "bolsa", 10, 10.0, "unit"),
        ("Cerveza Poker x 6 Latas", 1.0, "lata", 6, 6.0, "unit"),
        ("Atun Van Camps 4 Latas x 160g", 160.0, "g", 4, 6.4, "100g"),
        ("Leche Alpina 6 Bolsas x 900ml", 900.0, "ml", 6, 5.4, "L"),
        ("Huevos Kikes AAX30", 1.0, "huevo", 30, 30.0, "unit"),
        ("Huevos Rojo AX30", 1.0, "huevo", 30, 30.0, "unit"),
        ("AAX30", 1.0, "und", 30, 30.0, "unit"),
        ("AX30", 1.0, "und", 30, 30.0, "unit"),
        # Measure lookahead guard: "x 160g" / "x 160 g" never misparsed as 160 units
        ("Atun Lomitos x 160g", 160.0, "g", 1, 1.6, "100g"),
        ("Atun Lomitos x 160 g", 160.0, "g", 1, 1.6, "100g"),
        ("Sardinas x 160ml", 160.0, "ml", 1, 0.16, "L"),
        # Length / meter unit support (m, mt, mts, metro, metros)
        ("Papel Higiénico 33 Mts x 4 Rollos", 33.0, "m", 4, 132.0, "m"),
        ("Papel Higienico Familia 4 Rollos x 33 Mts", 33.0, "m", 4, 132.0, "m"),
        ("Papel Aluminio 7 Metros", 7.0, "m", 1, 7.0, "m"),
        ("Papel Vinipel 30m", 30.0, "m", 1, 30.0, "m"),
        ("Toalla Cocina 2 Rollos x 25 Mt", 25.0, "m", 2, 50.0, "m"),
        ("Cinta Embalar 1 Metro", 1.0, "m", 1, 1.0, "m"),
    ],
)
def test_parse_pack_rastreaycompra_heuristics(
    raw: str,
    expected_qty: float,
    expected_unit: str,
    expected_count: int,
    expected_base: float,
    expected_norm: str,
) -> None:
    spec = parse_pack(raw)
    assert spec.qty == pytest.approx(expected_qty)
    assert spec.unit == expected_unit
    assert spec.count == expected_count
    assert spec.base_amount == pytest.approx(expected_base)
    assert spec.norm_unit == expected_norm


def test_is_total_pack_measure_and_negative_lookahead_edge_cases() -> None:
    assert is_total_pack_measure("Arroz Paca 11,35 Kg x25 Unds", Decimal("11.35"), "kg", 25)
    assert is_total_pack_measure("Aceite 20L x 3 Unds", Decimal("20"), "l", 3)
    assert not is_total_pack_measure("Leche 1.3L x 6unds", Decimal("1.3"), "l", 6)
    assert not is_total_pack_measure("Colgate Total 75ml x 3", Decimal("75"), "ml", 3)
    assert not is_total_pack_measure("Papel 33 Mts x 4 Rollos", Decimal("33"), "m", 4)

    # Embedded alphanumeric tokens like BOX30 or product codes with non-supported suffixes
    assert parse_pack_optional("Producto BOX30") is None
    assert parse_pack_optional("Cinta x 160cm") is None


def test_length_meter_normalization_inv8() -> None:
    # 13.200 COP = 1_320_000 centavos for 33 Mts x 4 Rollos = 132 m => 10_000 centavos / m
    unit_price, norm_unit = normalize_unit_price(
        1_320_000, "Papel Higiénico 33 Mts x 4 Rollos"
    )
    assert type(unit_price) is int
    assert unit_price == 10_000
    assert norm_unit == "m"

    offer = Offer(
        merchant_id="exito",
        sku="ph-33-4",
        name="Papel Higiénico 33 Mts x 4 Rollos",
        price=1_320_000,
        observed_at=datetime.now(tz=UTC),
    )
    norm_offer = normalize_offer(offer)
    assert norm_offer.norm_unit == "m"
    assert norm_offer.pack_unit == "m"
    assert norm_offer.pack_qty == pytest.approx(132.0)
    assert norm_offer.unit_price_norm == 10_000


def test_egg_grade_and_attribute_extraction() -> None:
    t1 = tokenize_product("Huevos Kikes AAA x15 Rojo")
    assert "aaa" in t1.attributes
    assert "rojo" in t1.attributes
    assert t1.pack is not None
    assert t1.pack.base_amount == pytest.approx(15.0)

    t2 = tokenize_product("Huevos Avinal AAx30 Blanco")
    assert "aa" in t2.attributes
    assert "blanco" in t2.attributes
    assert t2.pack is not None
    assert t2.pack.base_amount == pytest.approx(30.0)

    assert "tipo_a" in extract_attributes("Huevos tipo A x12")
    assert "jumbo" in extract_attributes("Huevos Jumbo Kikes x12")
    assert "tipo_a" not in extract_attributes("Aceite a granel 1L")


def test_dimension_usage_extraction_and_offer_price_formatting() -> None:
    assert extract_dimensions("Bolsa de Basura 65x80 cm") == frozenset({"dim:65x80"})
    assert extract_dimensions("BOLSA BASURA ROLLO 65X80 x 10U") == frozenset({"dim:65x80"})
    assert extract_dimensions("Bolsa para basura apartamento 51x76 cm") == frozenset({"dim:51x76"})
    # Must NOT treat count x mass/volume as physical dimensions
    assert extract_dimensions("Panelita Copelia Dulce con Leche 12x20 g") == frozenset()
    assert extract_dimensions("Leche Colanta 6x1000 ml") == frozenset()

    papelera_attrs = extract_attributes("BOLSA BASURA PAPELERA LAVANDA *30UND")
    assert "uso_papelera" in papelera_attrs
    assert "uso_mascota" in extract_attributes("Bolsas Mascota x50 und")
    assert "con_sal" in extract_attributes("Mantequilla con Sal Colanta 250 g")
    assert "sin_sal" in extract_attributes("Mantequilla Sin Sal Alpina 250 g")

    assert format_unit_price(782_000, "100g") == "$7.820/100g"
    assert format_unit_price(35_600, "unit") == "$356/u"
    assert format_unit_price(None, "unit") == ""

    butter = Offer(
        merchant_id="exito",
        sku="B1",
        name="Mantequilla ALPINA sin sal (250 gr)",
        price=1_955_000,
        observed_at=datetime.now(tz=UTC),
    )
    assert format_offer_price(butter) == "$19.550 · $7.820/100g"


def test_gender_and_format_attribute_extraction() -> None:
    assert "genero_mujer" in extract_attributes("Desodorante REXONA clinical mujer (60 gr)")
    assert "genero_hombre" in extract_attributes("Desodorante REXONA clinical hombre (60 gr)")
    assert "genero_mujer" in extract_attributes("En Crema Rexona Clinical Women Classic 48g")
    assert "genero_hombre" in extract_attributes("Nivea Men Black & White 50 ml")

    assert "formato_rollon" in extract_attributes("Desodorante Mujer Rexona Clinical Roll-On 50 ml")
    assert "formato_rollon" in extract_attributes("DEO ROLL REXONA CLINICAL CLASSIC *50ML")
    assert "formato_crema" in extract_attributes("En Crema Rexona Clinical Classic x 48gr")
    assert "formato_barra" in extract_attributes("Desodorante Rexona clinical barra (46 gr)")
    assert "formato_aerosol" in extract_attributes("DEO CLINICAL AERO *91G")
    assert "formato_esparcible" in extract_attributes("Mantequilla COLANTA con sal esparcible 125g")
    # Toilet paper "rollo" must NOT be confused with "roll" / roll-on format
    assert "formato_rollon" not in extract_attributes("Papel Higiénico Familia 4 Rollos")
