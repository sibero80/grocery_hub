"""Spanish grocery unit parsing, price normalization, and attribute extraction (NFR-3, INV-8)."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, replace
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import TYPE_CHECKING, Final

from .money import Money, ensure_money, format_cop

if TYPE_CHECKING:
    from .models import NormUnit, Offer

# Colombian supermarket pound (libra colombiana) = 500 g.
COLOMBIAN_LB_GRAMS: Final[Decimal] = Decimal("500")
AVOIRDUPOIS_OZ_GRAMS: Final[Decimal] = Decimal("28.349523125")
FLUID_OZ_ML: Final[Decimal] = Decimal("29.5735295625")
GALLON_ML: Final[Decimal] = Decimal("3785.411784")
# Per-package sanity cap (40 kg or 40 L) for bulk-pack total-measure disambiguation.
BULK_TOTAL_PACK_CAP_BASE: Final[Decimal] = Decimal("40000")

_MASS_FACTORS_G: Final[dict[str, tuple[str, Decimal]]] = {
    "mg": ("mg", Decimal("0.001")),
    "g": ("g", Decimal("1")),
    "gr": ("g", Decimal("1")),
    "grs": ("g", Decimal("1")),
    "gm": ("g", Decimal("1")),
    "gms": ("g", Decimal("1")),
    "gramo": ("g", Decimal("1")),
    "gramos": ("g", Decimal("1")),
    "kg": ("kg", Decimal("1000")),
    "kl": ("kg", Decimal("1000")),
    "kilo": ("kg", Decimal("1000")),
    "kilos": ("kg", Decimal("1000")),
    "kilogramo": ("kg", Decimal("1000")),
    "kilogramos": ("kg", Decimal("1000")),
    "lb": ("lb", COLOMBIAN_LB_GRAMS),
    "lbs": ("lb", COLOMBIAN_LB_GRAMS),
    "libra": ("lb", COLOMBIAN_LB_GRAMS),
    "libras": ("lb", COLOMBIAN_LB_GRAMS),
    "oz": ("oz", AVOIRDUPOIS_OZ_GRAMS),
    "onza": ("oz", AVOIRDUPOIS_OZ_GRAMS),
    "onzas": ("oz", AVOIRDUPOIS_OZ_GRAMS),
}

_VOLUME_FACTORS_ML: Final[dict[str, tuple[str, Decimal]]] = {
    "ml": ("ml", Decimal("1")),
    "cc": ("ml", Decimal("1")),
    "cm3": ("ml", Decimal("1")),
    "mililitro": ("ml", Decimal("1")),
    "mililitros": ("ml", Decimal("1")),
    "l": ("l", Decimal("1000")),
    "lt": ("l", Decimal("1000")),
    "lts": ("l", Decimal("1000")),
    "litro": ("l", Decimal("1000")),
    "litros": ("l", Decimal("1000")),
    "floz": ("floz", FLUID_OZ_ML),
    "gal": ("gal", GALLON_ML),
    "galon": ("gal", GALLON_ML),
    "galones": ("gal", GALLON_ML),
}

_LENGTH_FACTORS_M: Final[dict[str, tuple[str, Decimal]]] = {
    "m": ("m", Decimal("1")),
    "mt": ("m", Decimal("1")),
    "mts": ("m", Decimal("1")),
    "metro": ("m", Decimal("1")),
    "metros": ("m", Decimal("1")),
}

_COUNT_UNITS: Final[dict[str, str]] = {
    "u": "und",
    "un": "und",
    "und": "und",
    "unds": "und",
    "unidad": "und",
    "unidades": "und",
    "pqt": "pqt",
    "pqte": "pqt",
    "paquete": "pqt",
    "paquetes": "pqt",
    "pack": "pack",
    "pck": "pack",
    "pk": "pack",
    "rollo": "rollo",
    "rollos": "rollo",
    "sobre": "sobre",
    "sobres": "sobre",
    "huevo": "huevo",
    "huevos": "huevo",
    "bolsa": "bolsa",
    "bolsas": "bolsa",
    "lata": "lata",
    "latas": "lata",
    "tableta": "tableta",
    "tabletas": "tableta",
    "capsula": "capsula",
    "capsulas": "capsula",
}

_ALL_MEASURE_UNITS: Final[tuple[str, ...]] = tuple(
    sorted(
        (*_MASS_FACTORS_G.keys(), *_VOLUME_FACTORS_ML.keys(), *_LENGTH_FACTORS_M.keys()),
        key=len,
        reverse=True,
    )
)
_MEASURE_UNIT_ALT: Final[str] = "|".join(re.escape(u) for u in _ALL_MEASURE_UNITS)
_COUNT_UNIT_ALT: Final[str] = "|".join(
    re.escape(u) for u in sorted(_COUNT_UNITS.keys(), key=len, reverse=True)
)
_NON_COUNT_UNIT_LOOKAHEAD: Final[str] = "|".join(
    re.escape(u)
    for u in sorted((*_ALL_MEASURE_UNITS, "cm", "mm"), key=len, reverse=True)
)
_NUM_PATTERN: Final[str] = r"(?:\d{1,3}(?:\.\d{3})+|\d+(?:[.,]\d+)?)"
_MUL: Final[str] = "[x\u00d7*]"

_COUNT_NEG_LOOKAHEAD: Final[str] = (
    rf"(?!\s*(?:{_NON_COUNT_UNIT_LOOKAHEAD}|fl\.?\s*oz)\b)"
)
_BULK_TOTAL_KEYWORDS_RE = re.compile(
    r"\b(?:paca|pacas|fardo|fardos|arroba|arrobas|total)\b",
    re.IGNORECASE,
)
_DIMENSION_RE = re.compile(
    rf"\b(?P<w>\d{{2,3}})\s*[x\u00d7*]\s*(?P<h>\d{{2,3}})(?:\s*cm\b)?"
    rf"(?!\s*(?:{_MEASURE_UNIT_ALT}|{_COUNT_UNIT_ALT})\b)",
    re.IGNORECASE,
)

# Pre-compiled pack patterns ordered from most specific to least specific.
_MULTI_COUNT_FIRST_RE = re.compile(
    rf"(?P<count>\d+)\s*(?:{_COUNT_UNIT_ALT})?\s*{_MUL}\s*"
    rf"(?P<qty>{_NUM_PATTERN})\s*(?P<unit>{_MEASURE_UNIT_ALT})\b",
    re.IGNORECASE,
)
_MULTI_PACK_PREFIX_RE = re.compile(
    rf"(?:\bpack\s*{_MUL}?\s*(?P<pack_n>\d+)|"
    rf"\bp(?P<p_buy>\d+)ll(?P<p_get>\d+))\s*{_MUL}?\s*"
    rf"(?P<qty>{_NUM_PATTERN})\s*(?P<unit>{_MEASURE_UNIT_ALT})\b",
    re.IGNORECASE,
)
_MULTI_QTY_FIRST_RE = re.compile(
    rf"(?:{_MUL}\s*)?(?P<qty>{_NUM_PATTERN})\s*(?P<unit>{_MEASURE_UNIT_ALT})\s*"
    rf"(?:{_MUL}\s*)?(?P<count>\d+)\s*(?:{_COUNT_UNIT_ALT})\b",
    re.IGNORECASE,
)
_MULTI_COUNT_UN_BEFORE_QTY_RE = re.compile(
    rf"\b(?P<count>\d+)\s*(?:{_COUNT_UNIT_ALT})\s+"
    rf"(?P<qty>{_NUM_PATTERN})\s*(?P<unit>{_MEASURE_UNIT_ALT})\b",
    re.IGNORECASE,
)
_FL_OZ_RE = re.compile(
    rf"(?:{_MUL}\s*)?(?P<qty>{_NUM_PATTERN})\s*fl\.?\s*oz\b",
    re.IGNORECASE,
)
_SINGLE_MEASURE_RE = re.compile(
    rf"(?:(?P<prefix>{_MUL})\s*)?(?P<qty>{_NUM_PATTERN})\s*(?P<unit>{_MEASURE_UNIT_ALT})\b",
    re.IGNORECASE,
)
_EGG_CARTON_RE = re.compile(
    rf"\b(?:AA+|A)\s*{_MUL}\s*(?P<count>\d+){_COUNT_NEG_LOOKAHEAD}"
    rf"(?:\s*(?P<unit>{_COUNT_UNIT_ALT})\b)?(?![a-z0-9%])",
    re.IGNORECASE,
)
_COUNT_PACK_RE = re.compile(
    rf"(?:\b(?P<pack_word>pack|pqt|pqte|paquete|paquetes)\s*{_MUL}?\s*"
    rf"(?P<pack_n>\d+){_COUNT_NEG_LOOKAHEAD}(?![a-z0-9%])|"
    rf"(?<!\w)(?P<prefix>{_MUL})\s*(?P<x_n>\d+){_COUNT_NEG_LOOKAHEAD}"
    rf"(?:\s*(?P<x_unit>{_COUNT_UNIT_ALT})\b)?(?![a-z0-9%])|"
    rf"\b(?P<n_before>\d+)\s*(?P<unit_after>{_COUNT_UNIT_ALT})\b)",
    re.IGNORECASE,
)
_NAMED_PACK_COUNT_RE = re.compile(
    r"\b(?P<word>duopack|duo\s+pack|tripack|tri\s+pack|fourpack|four\s+pack|sixpack|six\s+pack|"
    r"twelvepack|12pack|6pack|4pack|3pack|2pack)\b",
    re.IGNORECASE,
)
_BARE_UNIT_WORD_RE = re.compile(
    r"\b(?P<word>kilo|kilogramo|litro|unidad|und)\b",
    re.IGNORECASE,
)

_NAMED_PACK_COUNTS: Final[dict[str, int]] = {
    "sixpack": 6,
    "six pack": 6,
    "6pack": 6,
    "fourpack": 4,
    "four pack": 4,
    "4pack": 4,
    "tripack": 3,
    "tri pack": 3,
    "3pack": 3,
    "twelvepack": 12,
    "12pack": 12,
    "duopack": 2,
    "duo pack": 2,
    "2pack": 2,
}

# Multi-word Spanish grocery attributes (matched on accent-folded lowercase text).
_PHRASE_ATTRIBUTES: Final[tuple[tuple[str, str], ...]] = (
    ("extra virgen", "extra_virgen"),
    ("virgen extra", "extra_virgen"),
    ("virge extra", "extra_virgen"),
    ("sin azucar", "sin_azucar"),
    ("cero azucar", "sin_azucar"),
    ("0% azucar", "sin_azucar"),
    ("sin grasa", "sin_grasa"),
    ("cero grasa", "sin_grasa"),
    ("0% grasa", "sin_grasa"),
    ("baja en grasa", "baja_grasa"),
    ("bajo en grasa", "baja_grasa"),
    ("50% menos grasa", "baja_grasa"),
    ("bajo en sodio", "bajo_sodio"),
    ("con sal", "con_sal"),
    ("sin sal", "sin_sal"),
    ("sin gluten", "sin_gluten"),
    ("libre de gluten", "sin_gluten"),
    ("en polvo", "polvo"),
    ("larga vida", "larga_vida"),
    ("tetra pak", "tetrapak"),
    ("prendas oscuras", "prendas_oscuras"),
    ("ropa delicada", "ropa_delicada"),
    ("extra grande", "tam_extragrande"),
    ("a granel", "granel"),
    ("roll on", "formato_rollon"),
    ("roll-on", "formato_rollon"),
    ("en crema", "formato_crema"),
    ("en barra", "formato_barra"),
    ("en gel", "formato_gel"),
    ("en aerosol", "formato_aerosol"),
    ("en spray", "formato_aerosol"),
    ("para hombre", "genero_hombre"),
    ("for men", "genero_hombre"),
    ("para mujer", "genero_mujer"),
    ("for women", "genero_mujer"),
)

# Single-word Spanish grocery attributes -> canonical attribute tag.
_WORD_ATTRIBUTES: Final[dict[str, str]] = {
    "deslactosada": "deslactosada",
    "deslactosado": "deslactosada",
    "entera": "entera",
    "entero": "entera",
    "semidescremada": "semidescremada",
    "semidescremado": "semidescremada",
    "descremada": "descremada",
    "descremado": "descremada",
    "uht": "uht",
    "pasteurizada": "pasteurizada",
    "pasteurizado": "pasteurizada",
    "ultrafiltrada": "ultrafiltrada",
    "condensada": "condensada",
    "evaporada": "evaporada",
    "saborizada": "saborizada",
    "azucarada": "azucarada",
    "polvo": "polvo",
    "liquido": "liquido",
    "liquida": "liquido",
    "tajado": "tajado",
    "tajada": "tajado",
    "tajadas": "tajado",
    "molido": "molido",
    "molida": "molido",
    "rallado": "rallado",
    "rallada": "rallado",
    "integral": "integral",
    "blanco": "blanco",
    "blanca": "blanco",
    "light": "light",
    "ligera": "light",
    "ligero": "light",
    "slight": "light",
    "zero": "sin_azucar",
    "extravirgen": "extra_virgen",
    "extravir": "extra_virgen",
    "virgen": "virgen",
    "organico": "organico",
    "organica": "organico",
    "natural": "natural",
    "puro": "puro",
    "pura": "puro",
    "premium": "premium",
    "premiun": "premium",
    "gourmet": "gourmet",
    "artesano": "artesanal",
    "artesanal": "artesanal",
    "parbolizado": "parbolizado",
    "risotto": "risotto",
    "jazmin": "jazmin",
    "basmati": "basmati",
    "vegetal": "vegetal",
    "oliva": "oliva",
    "girasol": "girasol",
    "canola": "canola",
    "soya": "soya",
    "aguacate": "aguacate",
    "coco": "coco",
    "ajonjoli": "ajonjoli",
    "chocolate": "chocolate",
    "fresa": "fresa",
    "vainilla": "vainilla",
    "melocoton": "melocoton",
    "arequipe": "arequipe",
    "floral": "floral",
    "lavanda": "lavanda",
    "citronela": "citronela",
    "citrus": "citrus",
    "pino": "pino",
    "limon": "limon",
    "bicarbonato": "bicarbonato",
    "oxigeno": "oxigeno",
    "bicloro": "bicloro",
    "multiusos": "multiusos",
    "ultrablancos": "ultrablancos",
    "baby": "baby",
    "vitaminas": "vitaminado",
    "vitaminado": "vitaminado",
    "economico": "economico",
    "estandar": "estandar",
    "dietetico": "light",
    "aaa": "aaa",
    "aa": "aa",
    "jumbo": "jumbo",
    "rojo": "rojo",
    "rojos": "rojo",
    "blancos": "blanco",
    "criollo": "criollo",
    "criollos": "criollo",
    "campesino": "campesino",
    "campesinos": "campesino",
    "papelera": "uso_papelera",
    "bano": "uso_papelera",
    "apartamento": "uso_apartamento",
    "cocina": "uso_cocina",
    "residencia": "uso_residencia",
    "industrial": "uso_industrial",
    "jardin": "uso_industrial",
    "jardineria": "uso_industrial",
    "mascota": "uso_mascota",
    "mascotas": "uso_mascota",
    "perro": "uso_mascota",
    "perros": "uso_mascota",
    "gato": "uso_mascota",
    "gatos": "uso_mascota",
    "pequeno": "tam_pequeno",
    "pequena": "tam_pequeno",
    "mediano": "tam_mediano",
    "mediana": "tam_mediano",
    "grande": "tam_grande",
    "extragrande": "tam_extragrande",
    "hombre": "genero_hombre",
    "hombres": "genero_hombre",
    "men": "genero_hombre",
    "masculino": "genero_hombre",
    "caballero": "genero_hombre",
    "mujer": "genero_mujer",
    "mujeres": "genero_mujer",
    "women": "genero_mujer",
    "woman": "genero_mujer",
    "femenino": "genero_mujer",
    "femenina": "genero_mujer",
    "dama": "genero_mujer",
    "lady": "genero_mujer",
    "roll": "formato_rollon",
    "rollon": "formato_rollon",
    "crema": "formato_crema",
    "cream": "formato_crema",
    "barra": "formato_barra",
    "stick": "formato_barra",
    "aerosol": "formato_aerosol",
    "aero": "formato_aerosol",
    "spray": "formato_aerosol",
    "gel": "formato_gel",
    "esparcible": "formato_esparcible",
}

_PACKAGING_WORDS: Final[dict[str, str]] = {
    "tetrapak": "tetrapak",
    "tpak": "tetrapak",
    "tetra": "tetrapak",
    "bolsa": "bolsa",
    "bols": "bolsa",
    "bsa": "bolsa",
    "botella": "botella",
    "pet": "pet",
    "lata": "lata",
    "frasco": "frasco",
    "tarro": "tarro",
    "doypack": "doypack",
    "caja": "caja",
    "bandeja": "bandeja",
    "vaso": "vaso",
    "repuesto": "repuesto",
    "granel": "granel",
}

_STOPWORDS: Final[frozenset[str]] = frozenset(
    {
        "de",
        "del",
        "la",
        "las",
        "el",
        "los",
        "en",
        "con",
        "y",
        "e",
        "a",
        "al",
        "para",
        "por",
        "sin",
        "x",
        "peso",
        "aprox",
        "neto",
    }
)

_TOKEN_TYPO_MAP: Final[dict[str, str]] = {
    "premiun": "premium",
    "extravir": "extravirgen",
    "bols": "bolsa",
    "bolsas": "bolsa",
    "bsa": "bolsa",
    "basuras": "basura",
    "tpak": "tetrapak",
    "slight": "light",
    "deo": "desodorante",
    "desod": "desodorante",
}


@dataclass(frozen=True, slots=True)
class PackSpec:
    """Structured representation of a parsed product pack / quantity specification."""

    qty: float
    unit: str
    count: int
    base_amount: float
    norm_unit: NormUnit
    raw_text: str

    def __post_init__(self) -> None:
        if self.qty <= 0:
            raise ValueError(f"PackSpec.qty must be > 0, got {self.qty}")
        if self.count <= 0:
            raise ValueError(f"PackSpec.count must be > 0, got {self.count}")
        if self.base_amount <= 0:
            raise ValueError(f"PackSpec.base_amount must be > 0, got {self.base_amount}")
        if self.norm_unit not in ("100g", "L", "m", "unit"):
            raise ValueError(f"Invalid PackSpec.norm_unit: {self.norm_unit!r}")


@dataclass(frozen=True, slots=True)
class ProductTokens:
    """Normalized tokens, attributes, packaging, and pack parsed from a product title."""

    normalized_text: str
    tokens: tuple[str, ...]
    core_tokens: tuple[str, ...]
    brand_tokens: tuple[str, ...]
    attributes: frozenset[str]
    packaging: frozenset[str]
    pack: PackSpec | None = None


def strip_accents(text: str) -> str:
    """Fold Unicode accents/diacritics to plain ASCII equivalents (es-CO safe)."""
    decomposed = unicodedata.normalize("NFKD", text)
    return "".join(ch for ch in decomposed if not unicodedata.combining(ch))


def normalize_text(text: str) -> str:
    """Lowercase, strip accents, and collapse punctuation/whitespace."""
    folded = strip_accents(text).lower()
    cleaned = re.sub("[^a-z0-9%.,/*\u00d7+\\s-]", " ", folded)
    return re.sub(r"\s+", " ", cleaned).strip()


def _parse_quantity_decimal(num_str: str, unit_key: str) -> Decimal:
    """Parse a Spanish/English quantity literal, handling es-CO thousands dots."""
    raw = num_str.strip()
    if "," in raw and "." in raw:
        last_comma = raw.rfind(",")
        last_dot = raw.rfind(".")
        if last_comma > last_dot:
            raw = raw.replace(".", "").replace(",", ".")
        else:
            raw = raw.replace(",", "")
    elif "," in raw:
        raw = raw.replace(",", ".")
    elif "." in raw and (
        (
            re.fullmatch(r"[1-9]\d{0,2}(?:\.\d{3})+", raw)
            and unit_key
            in {
                "mg",
                "g",
                "gr",
                "grs",
                "gm",
                "gms",
                "gramo",
                "gramos",
                "ml",
                "cc",
                "cm3",
                "mililitro",
                "mililitros",
            }
        )
        or re.fullmatch(r"\d{1,3}(?:\.\d{3}){2,}", raw)
    ):
        # Handle Spanish thousands dots like "1.000 G" or "3.000 Ml"
        raw = raw.replace(".", "")

    try:
        val = Decimal(raw)
    except InvalidOperation as exc:
        raise ValueError(f"Invalid quantity literal {num_str!r}") from exc
    if not val.is_finite() or val <= 0:
        raise ValueError(f"Quantity must be positive and finite, got {num_str!r}")
    return val


def _compute_norm_decimal(
    qty_dec: Decimal,
    unit_key: str,
    count: int,
    *,
    lb_grams: Decimal = COLOMBIAN_LB_GRAMS,
) -> tuple[str, Decimal, NormUnit]:
    """Compute canonical unit, exact Decimal base_amount, and NormUnit."""
    key = unit_key.lower()
    count_dec = Decimal(count)
    if key in _MASS_FACTORS_G:
        canon_unit, factor = _MASS_FACTORS_G[key]
        if canon_unit == "lb":
            factor = lb_grams
        total_grams = qty_dec * count_dec * factor
        base_dec = total_grams / Decimal("100")
        return canon_unit, base_dec, "100g"
    if key in _VOLUME_FACTORS_ML:
        canon_unit, factor = _VOLUME_FACTORS_ML[key]
        total_ml = qty_dec * count_dec * factor
        base_dec = total_ml / Decimal("1000")
        return canon_unit, base_dec, "L"
    if key in _LENGTH_FACTORS_M:
        canon_unit, factor = _LENGTH_FACTORS_M[key]
        total_meters = qty_dec * count_dec * factor
        return canon_unit, total_meters, "m"
    if key in _COUNT_UNITS:
        canon_unit = _COUNT_UNITS[key]
        base_dec = qty_dec * count_dec
        return canon_unit, base_dec, "unit"
    raise ValueError(f"Unsupported unit: {unit_key!r}")


def is_total_pack_measure(
    text: str,
    qty: Decimal | float | int,
    unit_key: str,
    count: int,
    *,
    lb_grams: Decimal = COLOMBIAN_LB_GRAMS,
) -> bool:
    """Return True when a multi-pack title states total net measure rather than per-unit."""
    if count <= 1:
        return False

    key = unit_key.lower()
    qty_dec = qty if isinstance(qty, Decimal) else Decimal(str(qty))
    if key in _MASS_FACTORS_G:
        canon_unit, factor = _MASS_FACTORS_G[key]
        if canon_unit == "lb":
            factor = lb_grams
        single_base = qty_dec * factor
    elif key in _VOLUME_FACTORS_ML:
        _, factor = _VOLUME_FACTORS_ML[key]
        single_base = qty_dec * factor
    else:
        return False

    if single_base * Decimal(count) > BULK_TOTAL_PACK_CAP_BASE:
        return True

    folded = strip_accents(text)
    if _BULK_TOTAL_KEYWORDS_RE.search(folded) is not None:
        return (
            single_base >= Decimal("2000")
            and (single_base / Decimal(count)) >= Decimal("100")
        )
    return False


def _make_pack_spec(
    qty_dec: Decimal,
    unit_key: str,
    count: int,
    raw_text: str,
    *,
    lb_grams: Decimal = COLOMBIAN_LB_GRAMS,
    source_text: str | None = None,
) -> PackSpec:
    effective_count = (
        1
        if source_text is not None
        and is_total_pack_measure(
            source_text, qty_dec, unit_key, count, lb_grams=lb_grams
        )
        else count
    )
    canon_unit, base_dec, norm_unit = _compute_norm_decimal(
        qty_dec, unit_key, effective_count, lb_grams=lb_grams
    )
    return PackSpec(
        qty=float(qty_dec),
        unit=canon_unit,
        count=effective_count,
        base_amount=float(base_dec),
        norm_unit=norm_unit,
        raw_text=raw_text.strip(),
    )


def _find_pack_match(
    text: str,
    *,
    lb_grams: Decimal = COLOMBIAN_LB_GRAMS,
) -> tuple[PackSpec, tuple[int, int]] | None:
    """Extract an explicit PackSpec and its character span from text, if present."""
    folded = strip_accents(text)

    # 1. Explicit "<count> [und] x <qty><unit>" (e.g. "6 und x 1000 ml", "6x1L", "6 x 900 ml")
    for match in _MULTI_COUNT_FIRST_RE.finditer(folded):
        start, end = match.span()
        # Avoid matching e.g. "50% x 1000ml" or attached alphanumeric prefix like "B4x1000ml"
        if start > 0 and (folded[start - 1].isalnum() or folded[start - 1] == "%"):
            continue
        count = int(match.group("count"))
        qty_str = match.group("qty")
        unit_key = match.group("unit").lower()
        if count <= 0:
            continue
        qty_dec = _parse_quantity_decimal(qty_str, unit_key)
        raw_span = text[start:end]
        return (
            _make_pack_spec(
                qty_dec,
                unit_key,
                count,
                raw_span,
                lb_grams=lb_grams,
                source_text=folded,
            ),
            (start, end),
        )

    # 2. "Pack X3 185 Ml" or "P4LL5*1000ML"
    if (m := _MULTI_PACK_PREFIX_RE.search(folded)) is not None:
        start, end = m.span()
        count = int(m.group("pack_n") or m.group("p_get"))
        qty_dec = _parse_quantity_decimal(m.group("qty"), m.group("unit").lower())
        return (
            _make_pack_spec(
                qty_dec,
                m.group("unit").lower(),
                count,
                text[start:end],
                lb_grams=lb_grams,
                source_text=folded,
            ),
            (start, end),
        )

    # 3. "<qty><unit> [x] <count> <count_unit>" (e.g. "x 1100ml x 6 Unidades", "33G 4Un")
    if (m := _MULTI_QTY_FIRST_RE.search(folded)) is not None:
        start, end = m.span()
        count = int(m.group("count"))
        unit_key = m.group("unit").lower()
        qty_dec = _parse_quantity_decimal(m.group("qty"), unit_key)
        return (
            _make_pack_spec(
                qty_dec,
                unit_key,
                count,
                text[start:end],
                lb_grams=lb_grams,
                source_text=folded,
            ),
            (start, end),
        )

    # 4. "<count> un <qty><unit>" (e.g. "3 Un 600 Ml")
    if (m := _MULTI_COUNT_UN_BEFORE_QTY_RE.search(folded)) is not None:
        start, end = m.span()
        count = int(m.group("count"))
        unit_key = m.group("unit").lower()
        qty_dec = _parse_quantity_decimal(m.group("qty"), unit_key)
        return (
            _make_pack_spec(
                qty_dec,
                unit_key,
                count,
                text[start:end],
                lb_grams=lb_grams,
                source_text=folded,
            ),
            (start, end),
        )

    # 5. Fluid ounces ("16 fl oz")
    if (m := _FL_OZ_RE.search(folded)) is not None:
        start, end = m.span()
        qty_dec = _parse_quantity_decimal(m.group("qty"), "floz")
        return (
            _make_pack_spec(qty_dec, "floz", 1, text[start:end], lb_grams=lb_grams),
            (start, end),
        )

    # 6. Single mass/volume/length measure (e.g. "500g", "1,5L", "3000GR", "33 Mts")
    # Prefer the last valid measure in the title (Colombian titles place pack size at the end)
    single_matches = [
        m
        for m in _SINGLE_MEASURE_RE.finditer(folded)
        if not (m.start() > 0 and folded[m.start() - 1] == "%")
    ]
    if single_matches:
        match = single_matches[-1]
        start, end = match.span()
        unit_key = match.group("unit").lower()
        qty_dec = _parse_quantity_decimal(match.group("qty"), unit_key)
        count = 1
        # Check for trailing/nearby Sixpack / Pack X<n> modifier (e.g. "1000Ml ... Sixpack")
        named_match = _NAMED_PACK_COUNT_RE.search(folded)
        if named_match:
            word = re.sub(r"\s+", " ", named_match.group("word").lower())
            # Note: "duopack" titles in Colombian stores (e.g. D1) frequently state combined net
            # weight, whereas Sixpack/Tripack/Fourpack multiply unit volume/weight.
            if word not in ("duopack", "duo pack", "2pack"):
                count = _NAMED_PACK_COUNTS[word]
        else:
            pack_only = re.search(rf"\bpack\s*{_MUL}\s*(\d+)\b", folded, re.IGNORECASE)
            if pack_only:
                count = int(pack_only.group(1))
        return (
            _make_pack_spec(
                qty_dec,
                unit_key,
                count,
                text[start:end],
                lb_grams=lb_grams,
                source_text=folded,
            ),
            (start, end),
        )

    # 7. Named pack without explicit measure (e.g. "Sixpack")
    named_match = _NAMED_PACK_COUNT_RE.search(folded)
    if named_match:
        start, end = named_match.span()
        word = re.sub(r"\s+", " ", named_match.group("word").lower())
        count = _NAMED_PACK_COUNTS[word]
        return (
            _make_pack_spec(Decimal("1"), "und", count, text[start:end], lb_grams=lb_grams),
            (start, end),
        )

    # 8. Egg-carton grade shorthand (e.g. "Huevos Kikes AAX30", "Huevos AX30")
    egg_match = _EGG_CARTON_RE.search(folded)
    if egg_match:
        start, end = egg_match.span()
        count = int(egg_match.group("count"))
        if count > 0:
            raw_unit = egg_match.group("unit")
            if raw_unit is not None:
                unit_key = raw_unit.lower()
            elif re.search(r"\bhuevos?\b", folded, re.IGNORECASE):
                unit_key = "huevo"
            else:
                unit_key = "und"
            return (
                _make_pack_spec(
                    Decimal("1"), unit_key, count, text[start:end], lb_grams=lb_grams
                ),
                (start, end),
            )

    # 9. Count-only pack (e.g. "X 12 UND", "x6", "x 12", "pqt x 4", "4 unidades", "6 bolsas")
    count_match = _COUNT_PACK_RE.search(folded)
    if count_match:
        start, end = count_match.span()
        # Guard against product codes like "1A" or percentages
        if not (start > 0 and folded[start - 1] == "%"):
            raw_count = (
                count_match.group("pack_n")
                or count_match.group("x_n")
                or count_match.group("n_before")
            )
            unit_key = (
                count_match.group("x_unit") or count_match.group("unit_after") or "und"
            ).lower()
            if count_match.group("pack_n") is not None:
                pack_word = (count_match.group("pack_word") or "pack").lower()
                unit_key = _COUNT_UNITS.get(pack_word, "pack")
            count = int(raw_count)
            if count > 0:
                return (
                    _make_pack_spec(
                        Decimal("1"), unit_key, count, text[start:end], lb_grams=lb_grams
                    ),
                    (start, end),
                )

    # 10. Bare unit word without number (e.g. "Bandeja Kilo", "Arandano Bandeja Unidad")
    bare_match = _BARE_UNIT_WORD_RE.search(folded)
    if bare_match:
        start, end = bare_match.span()
        word = bare_match.group("word").lower()
        return (
            _make_pack_spec(Decimal("1"), word, 1, text[start:end], lb_grams=lb_grams),
            (start, end),
        )

    return None


def parse_pack_optional(
    text: str,
    *,
    lb_grams: Decimal = COLOMBIAN_LB_GRAMS,
) -> PackSpec | None:
    """Parse pack quantity/unit from a Spanish product title or pack string, or return None."""
    if not text or not text.strip():
        return None
    found = _find_pack_match(text, lb_grams=lb_grams)
    return found[0] if found is not None else None


def parse_pack(
    text: str,
    *,
    lb_grams: Decimal = COLOMBIAN_LB_GRAMS,
) -> PackSpec:
    """Parse pack quantity/unit from a title or pack string, falling back to 1 unit."""
    found = parse_pack_optional(text, lb_grams=lb_grams)
    if found is not None:
        return found
    cleaned = text.strip() or "1 und"
    return PackSpec(
        qty=1.0,
        unit="und",
        count=1,
        base_amount=1.0,
        norm_unit="unit",
        raw_text=cleaned,
    )


def normalize_unit_price(
    price: Money,
    pack: PackSpec | str,
    *,
    lb_grams: Decimal = COLOMBIAN_LB_GRAMS,
) -> tuple[Money, NormUnit]:
    """Normalize an integer centavos price to centavos per '100g', 'L', 'm', or 'unit' (INV-8).

    Uses exact Decimal division rounded half-up to the nearest integer centavo.
    """
    checked_price = ensure_money(price, field_name="price")
    spec = parse_pack(pack, lb_grams=lb_grams) if isinstance(pack, str) else pack

    # Recompute exact Decimal denominator from spec.qty, spec.unit, spec.count so we
    # never propagate binary float error when dividing integer Money centavos.
    qty_dec = Decimal(str(spec.qty))
    _, base_dec, norm_unit = _compute_norm_decimal(
        qty_dec,
        spec.unit,
        spec.count,
        lb_grams=lb_grams,
    )
    normalized = (Decimal(checked_price) / base_dec).quantize(
        Decimal("1"),
        rounding=ROUND_HALF_UP,
    )
    return ensure_money(int(normalized), field_name="unit_price_norm"), norm_unit


def normalize_offer(
    offer: Offer,
    *,
    lb_grams: Decimal = COLOMBIAN_LB_GRAMS,
) -> Offer:
    """Return an Offer enriched with parsed pack fields and normalized integer unit price."""
    spec: PackSpec
    if offer.pack_qty is not None and offer.pack_unit:
        try:
            qty_dec = Decimal(str(offer.pack_qty))
            spec = _make_pack_spec(
                qty_dec,
                offer.pack_unit,
                1,
                f"{offer.pack_qty} {offer.pack_unit}",
                lb_grams=lb_grams,
            )
        except ValueError:
            spec = parse_pack(offer.name, lb_grams=lb_grams)
    else:
        spec = parse_pack(offer.name, lb_grams=lb_grams)

    unit_price_norm, norm_unit = normalize_unit_price(offer.price, spec, lb_grams=lb_grams)
    return replace(
        offer,
        pack_qty=offer.pack_qty if offer.pack_qty is not None else spec.qty * spec.count,
        pack_unit=offer.pack_unit if offer.pack_unit is not None else spec.unit,
        unit_price_norm=unit_price_norm,
        norm_unit=norm_unit,
    )


_UNIT_SUFFIX_LABELS: Final[dict[str, str]] = {
    "unit": "/u",
    "100g": "/100g",
    "L": "/L",
    "m": "/m",
}


def format_unit_price(unit_price_norm: Money | None, norm_unit: NormUnit | None) -> str:
    """Format normalized unit price like '$727/u' or '$7.820/100g'."""
    if unit_price_norm is None or norm_unit is None:
        return ""
    suffix = _UNIT_SUFFIX_LABELS.get(norm_unit, f"/{norm_unit}")
    return f"{format_cop(unit_price_norm)}{suffix}"


def format_offer_price(offer: Offer) -> str:
    """Format an Offer's total COP price plus normalized unit price when available."""
    enriched = (
        offer
        if offer.unit_price_norm is not None and offer.norm_unit is not None
        else normalize_offer(offer)
    )
    unit_str = format_unit_price(enriched.unit_price_norm, enriched.norm_unit)
    return f"{format_cop(enriched.price)} · {unit_str}" if unit_str else format_cop(enriched.price)


def extract_dimensions(text: str) -> frozenset[str]:
    """Extract canonical physical dimensions like 'dim:46x46' or 'dim:65x80'."""
    norm = normalize_text(text)
    dims: set[str] = set()
    for match in _DIMENSION_RE.finditer(norm):
        w = int(match.group("w"))
        h = int(match.group("h"))
        if 10 <= w <= 250 and 10 <= h <= 250:
            lo, hi = sorted((w, h))
            dims.add(f"dim:{lo}x{hi}")
    return frozenset(dims)


def extract_attributes(text: str) -> frozenset[str]:
    """Extract canonical Spanish grocery attributes (e.g. 'deslactosada', 'extra_virgen')."""
    norm = normalize_text(text)
    found: set[str] = set()

    for phrase, canonical in _PHRASE_ATTRIBUTES:
        if re.search(rf"\b{re.escape(phrase)}\b", norm):
            found.add(canonical)

    if re.search(r"\b(?:(?:tipo|grado)\s+a|huevos?\s+a)\b", norm):
        found.add("tipo_a")
    for compact_grade in re.finditer(r"\b(aaa|aa)\s*[x\u00d7*]\s*\d+", norm):
        found.add(compact_grade.group(1))

    for token in re.findall(r"[a-z0-9%]+", norm):
        if token in _WORD_ATTRIBUTES:
            found.add(_WORD_ATTRIBUTES[token])

    found.update(extract_dimensions(text))
    return frozenset(found)


def tokenize_product(
    text: str,
    *,
    brand: str | None = None,
    lb_grams: Decimal = COLOMBIAN_LB_GRAMS,
) -> ProductTokens:
    """Parse pack, attributes, packaging, and clean brand/core tokens from a product title."""
    found_pack = _find_pack_match(text, lb_grams=lb_grams)
    pack = found_pack[0] if found_pack is not None else None
    text_wo_pack = text
    if found_pack is not None:
        start, end = found_pack[1]
        text_wo_pack = f"{text[:start]} {text[end:]}"

    norm_full = normalize_text(text)
    norm_wo_pack = normalize_text(text_wo_pack)
    attributes = extract_attributes(text)

    brand_tokens_list: list[str] = []
    if brand:
        for raw_tok in re.findall(r"[a-z0-9]+", normalize_text(brand)):
            tok = _TOKEN_TYPO_MAP.get(raw_tok, raw_tok)
            if tok not in _STOPWORDS:
                brand_tokens_list.append(tok)
    brand_tokens = tuple(dict.fromkeys(brand_tokens_list))
    brand_set = set(brand_tokens)

    packaging_found: set[str] = set()
    tokens_list: list[str] = []
    core_tokens_list: list[str] = []

    for raw_tok in re.findall(r"[a-z0-9]+", norm_wo_pack):
        tok = _TOKEN_TYPO_MAP.get(raw_tok, raw_tok)
        if tok in _STOPWORDS:
            continue
        if tok in _PACKAGING_WORDS:
            packaging_found.add(_PACKAGING_WORDS[tok])
            continue
        tokens_list.append(tok)
        if tok not in brand_set:
            core_tokens_list.append(tok)

    return ProductTokens(
        normalized_text=norm_full,
        tokens=tuple(tokens_list),
        core_tokens=tuple(core_tokens_list),
        brand_tokens=brand_tokens,
        attributes=attributes,
        packaging=frozenset(packaging_found),
        pack=pack,
    )


__all__ = [
    "AVOIRDUPOIS_OZ_GRAMS",
    "BULK_TOTAL_PACK_CAP_BASE",
    "COLOMBIAN_LB_GRAMS",
    "FLUID_OZ_ML",
    "GALLON_ML",
    "PackSpec",
    "ProductTokens",
    "extract_attributes",
    "extract_dimensions",
    "format_offer_price",
    "format_unit_price",
    "is_total_pack_measure",
    "normalize_offer",
    "normalize_text",
    "normalize_unit_price",
    "parse_pack",
    "parse_pack_optional",
    "strip_accents",
    "tokenize_product",
]
