"""Deterministic 4-stage product matching engine and WP3b order-history bootstrapper (NFR-3)."""

from __future__ import annotations

import importlib
import re
from collections import defaultdict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from difflib import SequenceMatcher
from typing import TYPE_CHECKING, Any, Final, Literal, Protocol, runtime_checkable

from .models import (
    BrandPolicy,
    Demand,
    Match,
    MatchLevel,
    Offer,
    Option,
    Order,
    OrderLine,
    ProductLock,
)
from .units import (
    PackSpec,
    ProductTokens,
    extract_attributes,
    extract_dimensions,
    format_offer_price,
    normalize_offer,
    normalize_text,
    parse_pack_optional,
    tokenize_product,
)

if TYPE_CHECKING:
    from .dialog import UserDialogChannel
    from .llm_assistant import LocalLlmAssistant

type ConfirmedBy = Literal["auto", "owner", "order_history"]

try:
    _rapidfuzz_fuzz: Any = importlib.import_module("rapidfuzz.fuzz")
except ImportError:  # pragma: no cover - exercised when rapidfuzz is absent
    _rapidfuzz_fuzz = None

_INCOMPATIBLE_ATTR_PAIRS: Final[tuple[tuple[str, str], ...]] = (
    ("deslactosada", "entera"),
    ("sin_azucar", "azucarada"),
    ("integral", "blanco"),
    ("polvo", "liquido"),
    ("condensada", "deslactosada"),
    ("aaa", "aa"),
    ("aaa", "tipo_a"),
    ("aaa", "jumbo"),
    ("aa", "tipo_a"),
    ("aa", "jumbo"),
    ("con_sal", "sin_sal"),
    ("uso_papelera", "uso_cocina"),
    ("uso_papelera", "uso_apartamento"),
    ("uso_papelera", "uso_residencia"),
    ("uso_papelera", "uso_industrial"),
    ("uso_papelera", "uso_mascota"),
    ("uso_mascota", "uso_cocina"),
    ("uso_mascota", "uso_apartamento"),
    ("uso_mascota", "uso_residencia"),
    ("uso_mascota", "uso_industrial"),
    ("uso_industrial", "uso_apartamento"),
    ("genero_hombre", "genero_mujer"),
    ("formato_rollon", "formato_crema"),
    ("formato_rollon", "formato_barra"),
    ("formato_rollon", "formato_aerosol"),
    ("formato_rollon", "formato_gel"),
    ("formato_crema", "formato_barra"),
    ("formato_crema", "formato_aerosol"),
    ("formato_crema", "formato_gel"),
    ("formato_barra", "formato_aerosol"),
    ("formato_barra", "formato_gel"),
    ("formato_barra", "formato_esparcible"),
    ("formato_aerosol", "formato_gel"),
)

_BRAND_AGNOSTIC_CATEGORIES: Final[frozenset[str]] = frozenset({"aseo casa"})
_REQ_ATTR_SPLIT_RE: Final[re.Pattern[str]] = re.compile(r"[,;\n]+")

USO_SEARCH_WORDS: Final[dict[str, str]] = {
    "uso_papelera": "papelera",
    "uso_apartamento": "apartamento",
    "uso_cocina": "cocina",
    "uso_residencia": "residencia",
    "uso_industrial": "industrial",
    "uso_mascota": "mascota",
}

_GENERIC_HEAD_TOKENS: Final[frozenset[str]] = frozenset(
    {
        "alimento",
        "producto",
        "pack",
        "combo",
        "oferta",
        "mini",
        "super",
        "extra",
        "gran",
    }
)


@dataclass(frozen=True, slots=True)
class GrocyProduct:
    """Lightweight Grocy product catalog descriptor decoupled from grocy_client.py (§7, §11)."""

    id: int
    name: str
    barcodes: tuple[str, ...] = ()
    brand: str | None = None
    variant: str | None = None
    size_text: str | None = None
    category: str | None = None
    preferred_merchants: tuple[str, ...] = ()
    allow_substitutes: bool = True
    watch_price: bool = False
    parent_product_id: int | None = None
    is_generic_parent: bool = False
    brand_policy: BrandPolicy | None = None
    group_brand_policy: BrandPolicy | None = None
    product_lock: ProductLock | None = None
    required_attributes: tuple[str, ...] = ()
    search_query: str | None = None

    def __post_init__(self) -> None:
        if self.id <= 0:
            raise ValueError(f"GrocyProduct.id must be > 0, got {self.id}")
        if not self.name.strip():
            raise ValueError("GrocyProduct.name must be non-empty")

    @classmethod
    def from_grocy_dict(
        cls,
        data: Mapping[str, Any],
        *,
        barcodes: Sequence[str] = (),
        category: str | None = None,
        group_brand_policy: BrandPolicy | None = None,
        is_generic_parent: bool = False,
    ) -> GrocyProduct:
        """Build a GrocyProduct from a raw Grocy `/api/objects/products` item."""
        userfields = data.get("userfields") or {}
        if not isinstance(userfields, Mapping):
            userfields = {}

        pref_raw = userfields.get("preferred_merchants")
        if isinstance(pref_raw, str):
            preferred = tuple(p.strip() for p in pref_raw.split(",") if p.strip())
        elif isinstance(pref_raw, Sequence):
            preferred = tuple(str(p).strip() for p in pref_raw if str(p).strip())
        else:
            preferred = ()

        allow_sub_raw = userfields.get("allow_substitutes", True)
        if isinstance(allow_sub_raw, str):
            allow_subs = allow_sub_raw.strip().lower() not in {"0", "false", "no"}
        else:
            allow_subs = bool(allow_sub_raw)

        watch_raw = userfields.get("watch_price", False)
        if isinstance(watch_raw, str):
            watch_price = watch_raw.strip().lower() in {"1", "true", "yes", "si"}
        else:
            watch_price = bool(watch_raw)

        clean_barcodes = tuple(str(b).strip() for b in barcodes if str(b).strip())
        raw_parent = data.get("parent_product_id")
        parent_id = int(raw_parent) if raw_parent not in (None, "", 0, "0") else None
        return cls(
            id=int(data["id"]),
            name=str(data["name"]),
            barcodes=clean_barcodes,
            brand=str(userfields["brand"]).strip() if userfields.get("brand") else None,
            variant=str(userfields["variant"]).strip() if userfields.get("variant") else None,
            size_text=(
                str(userfields["size_text"]).strip() if userfields.get("size_text") else None
            ),
            category=category,
            preferred_merchants=preferred,
            allow_substitutes=allow_subs,
            watch_price=watch_price,
            parent_product_id=parent_id,
            is_generic_parent=is_generic_parent,
            brand_policy=parse_brand_policy(userfields.get("brand_policy")),
            group_brand_policy=group_brand_policy,
            product_lock=parse_product_lock(userfields.get("product_lock")),
            required_attributes=parse_required_attributes(userfields.get("required_attributes")),
            search_query=(
                str(userfields["search_query"]).strip()
                if userfields.get("search_query")
                else None
            ),
        )


def parse_brand_policy(value: Any) -> BrandPolicy | None:  # noqa: ANN401
    """Normalize a Grocy userfield string into a BrandPolicy literal, or None."""
    if not isinstance(value, str) or not value.strip():
        return None
    norm = normalize_text(value).replace("-", "_").replace(" ", "_")
    if norm == "brand_agnostic":
        return "brand_agnostic"
    if norm == "brand_preferred":
        return "brand_preferred"
    if norm == "brand_locked":
        return "brand_locked"
    return None


def parse_product_lock(value: Any) -> ProductLock | None:  # noqa: ANN401
    """Normalize a Grocy userfield string into a ProductLock literal, or None."""
    if not isinstance(value, str) or not value.strip():
        return None
    norm = normalize_text(value).replace("-", "_").replace(" ", "_")
    if norm == "none":
        return "none"
    if norm in ("type_locked", "type"):
        return "type_locked"
    if norm in ("sku_locked", "sku"):
        return "sku_locked"
    return None


def resolve_product_lock(
    grocy_product: GrocyProduct | None,
    demand: Demand | None = None,
) -> ProductLock:
    """Resolve effective product/SKU lock policy across Demand and GrocyProduct."""
    if demand is not None and demand.product_lock is not None:
        return demand.product_lock
    if grocy_product is not None and grocy_product.product_lock is not None:
        return grocy_product.product_lock
    return "none"


def parse_required_attributes(value: Any) -> tuple[str, ...]:  # noqa: ANN401
    """Parse comma/semicolon/newline-separated required attributes into normalized tokens."""
    if value is None:
        return ()
    raw_items: Sequence[str]
    if isinstance(value, str):
        raw_items = [part.strip() for part in _REQ_ATTR_SPLIT_RE.split(value) if part.strip()]
    elif isinstance(value, Sequence) and not isinstance(value, bytes):
        raw_items = [str(part).strip() for part in value if str(part).strip()]
    else:
        return ()
    seen: dict[str, None] = {}
    for item in raw_items:
        norm = normalize_text(item)
        if norm:
            seen[norm] = None
    return tuple(seen.keys())


def resolve_brand_policy(
    grocy_product: GrocyProduct | None,
    demand: Demand | None = None,
) -> BrandPolicy:
    """Resolve effective 3-tier BrandPolicy across Demand, GrocyProduct, and product group."""
    if demand is not None:
        if demand.brand_lock:
            return "brand_locked"
        if demand.brand_policy is not None:
            return demand.brand_policy
    if grocy_product is not None:
        if grocy_product.brand_policy is not None:
            return grocy_product.brand_policy
        if grocy_product.group_brand_policy is not None:
            return grocy_product.group_brand_policy
        if grocy_product.is_generic_parent and not grocy_product.brand:
            return "brand_agnostic"
        if (
            grocy_product.category
            and normalize_text(grocy_product.category) in _BRAND_AGNOSTIC_CATEGORIES
        ):
            return "brand_agnostic"
        if not grocy_product.brand or not grocy_product.brand.strip():
            return "brand_agnostic"
        if not grocy_product.allow_substitutes:
            return "brand_locked"
    return "brand_preferred"


@dataclass(frozen=True, slots=True)
class SkuMapping:
    """Persisted mapping between a Grocy product and a merchant SKU (§5.2 `sku_map`)."""

    grocy_product_id: int
    merchant_id: str
    sku: str
    level: MatchLevel
    confirmed_by: ConfirmedBy
    confirmed_at: datetime
    active: bool = True
    score: float = 1.0


@dataclass(frozen=True, slots=True)
class SkuMapDecision:
    """Confirmed owner/bootstrap decision returned so caller/store persists `sku_map`."""

    demand_id: str
    grocy_product_id: int | None
    merchant_id: str
    sku: str
    level: MatchLevel
    score: float
    confirmed_by: ConfirmedBy
    confirmed_at: datetime
    question_id: str
    offer: Offer


@runtime_checkable
class SkuMapStore(Protocol):
    """Lightweight protocol decoupling matcher.py from core/store.py."""

    def get_active_mapping(self, grocy_product_id: int, merchant_id: str) -> SkuMapping | None:
        """Return active confirmed SkuMapping for (grocy_product_id, merchant_id), if any."""
        ...

    def list_active_mappings(self, grocy_product_id: int) -> Sequence[SkuMapping]:
        """Return all active confirmed SkuMappings for a Grocy product."""
        ...

    def save_mapping(self, mapping: SkuMapping) -> None:
        """Persist or upsert an active SkuMapping."""
        ...


@dataclass(slots=True)
class InMemorySkuMapStore:
    """Deterministic in-memory SkuMapStore implementation for tests and callers."""

    _mappings: dict[tuple[int, str, str], SkuMapping] = field(default_factory=dict)

    def get_active_mapping(self, grocy_product_id: int, merchant_id: str) -> SkuMapping | None:
        """Return the latest active mapping for (grocy_product_id, merchant_id)."""
        candidates = [
            m
            for (gid, mid, _sku), m in self._mappings.items()
            if gid == grocy_product_id and mid == merchant_id and m.active
        ]
        if not candidates:
            return None
        return max(candidates, key=lambda m: m.confirmed_at)

    def list_active_mappings(self, grocy_product_id: int) -> Sequence[SkuMapping]:
        """Return all active mappings for grocy_product_id."""
        return [
            m
            for (gid, _mid, _sku), m in sorted(self._mappings.items())
            if gid == grocy_product_id and m.active
        ]

    def save_mapping(self, mapping: SkuMapping) -> None:
        """Store or overwrite mapping keyed by (grocy_product_id, merchant_id, sku)."""
        self._mappings[(mapping.grocy_product_id, mapping.merchant_id, mapping.sku)] = mapping


@dataclass(frozen=True, slots=True)
class ProposedGrocyProduct:
    """Proposal to create a missing Grocy product after explicit owner confirmation (§7)."""

    name: str
    brand: str | None = None
    variant: str | None = None
    size_text: str | None = None
    barcode: str | None = None
    demand_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        """Serialize proposal to JSON-compatible dict."""
        return {
            "name": self.name,
            "brand": self.brand,
            "variant": self.variant,
            "size_text": self.size_text,
            "barcode": self.barcode,
            "demand_id": self.demand_id,
        }


@dataclass(frozen=True, slots=True)
class MatcherConfig:
    """Configurable weights and thresholds for deterministic matching (§7)."""

    weight_brand: float = 0.25
    weight_token_set: float = 0.40
    weight_variant: float = 0.15
    weight_pack_size: float = 0.20
    auto_accept: float = 0.85
    ask_owner: float = 0.60
    bootstrap_auto_threshold: float = 0.92
    bootstrap_batch_size: int = 5
    max_candidates_to_ask: int = 3
    ask_timeout_s: int = 3600
    use_rapidfuzz: bool = True
    substitution_min_similarity: float = 0.30

    def __post_init__(self) -> None:
        weights = (
            self.weight_brand,
            self.weight_token_set,
            self.weight_variant,
            self.weight_pack_size,
        )
        if any(w < 0 for w in weights) or sum(weights) <= 0:
            raise ValueError("MatcherConfig weights must be non-negative with positive sum")
        if not 0.0 <= self.ask_owner <= self.auto_accept <= 1.0:
            raise ValueError(
                f"Expected 0 <= ask_owner ({self.ask_owner}) <= "
                f"auto_accept ({self.auto_accept}) <= 1"
            )
        if not 0.0 <= self.bootstrap_auto_threshold <= 1.0:
            raise ValueError("bootstrap_auto_threshold must be in [0, 1]")
        if self.bootstrap_batch_size <= 0:
            raise ValueError("bootstrap_batch_size must be > 0")
        if self.max_candidates_to_ask <= 0:
            raise ValueError("max_candidates_to_ask must be > 0")


@dataclass(frozen=True, slots=True)
class MatchScoreBreakdown:
    """Detailed component breakdown for a Stage 3 attribute match score."""

    total: float
    brand_score: float
    token_set_score: float
    variant_score: float
    pack_size_score: float
    brand_matched: bool
    same_size: bool
    level: MatchLevel
    in_band: bool = True
    req_attrs_matched: bool = True
    incompatible_attrs: bool = False


@dataclass(frozen=True, slots=True)
class DemandMatchResult:
    """Output of matching a single Demand against merchant Offers."""

    demand_id: str
    matches: tuple[Match, ...] = ()
    decisions: tuple[SkuMapDecision, ...] = ()
    proposed_grocy_product: ProposedGrocyProduct | None = None
    grocy_creation_approved: bool = False
    needs_confirmation: bool = False
    pending_question_ids: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class BootstrapCandidate:
    """Lower-confidence order-history line queued for batched owner confirmation (WP3b)."""

    merchant_id: str
    order_external_id: str
    line: OrderLine
    grocy_product: GrocyProduct
    level: MatchLevel
    score: float


@dataclass(frozen=True, slots=True)
class BootstrapResult:
    """Result of WP3b order-history mining across past Orders."""

    auto_mapped: tuple[SkuMapping, ...] = ()
    owner_confirmed: tuple[SkuMapping, ...] = ()
    pending_confirmations: tuple[BootstrapCandidate, ...] = ()
    unmatched_lines: tuple[tuple[str, OrderLine], ...] = ()
    batch_question_ids: tuple[str, ...] = ()


def _pure_python_token_set_similarity(tokens_a: Sequence[str], tokens_b: Sequence[str]) -> float:
    """Deterministic stdlib token-set + difflib similarity in [0.0, 1.0]."""
    set_a = set(tokens_a)
    set_b = set(tokens_b)
    if not set_a or not set_b:
        return 0.0
    if set_a == set_b:
        return 1.0

    inter = set_a & set_b
    rem_a = sorted(set_a - inter)
    rem_b = sorted(set_b - inter)

    # Fuzzy-pair remaining tokens with high character similarity (e.g. plural/typos)
    fuzzy_hits = 0.0
    used_b: set[int] = set()
    for ta in rem_a:
        best_r = 0.0
        best_idx = -1
        for idx, tb in enumerate(rem_b):
            if idx in used_b:
                continue
            r = SequenceMatcher(None, ta, tb).ratio()
            if r > best_r:
                best_r = r
                best_idx = idx
        if best_r >= 0.84 and best_idx >= 0:
            used_b.add(best_idx)
            fuzzy_hits += best_r

    sorted_inter = " ".join(sorted(inter))
    joined_a = " ".join([*sorted(inter), *rem_a])
    joined_b = " ".join([*sorted(inter), *rem_b])

    seq_ratios = [SequenceMatcher(None, joined_a, joined_b).ratio()]
    if sorted_inter:
        seq_ratios.append(SequenceMatcher(None, sorted_inter, joined_a).ratio())
        seq_ratios.append(SequenceMatcher(None, sorted_inter, joined_b).ratio())
    token_set_ratio = max(seq_ratios)

    effective_overlap = len(inter) + fuzzy_hits
    f1 = (2.0 * effective_overlap) / (len(set_a) + len(set_b))
    # Blend containment (token_set_ratio) with symmetric F1 so unrelated extra words
    # (e.g. "alimento para perro con leche") cannot masquerade as a 1.0 match.
    return min(1.0, max(0.0, 0.30 * token_set_ratio + 0.70 * f1))


def token_set_similarity(
    text_a: str | Sequence[str],
    text_b: str | Sequence[str],
    *,
    use_rapidfuzz: bool = True,
) -> float:
    """Compute normalized token-set similarity in [0.0, 1.0] with stdlib fallback."""
    tokens_a = (
        tokenize_product(text_a).tokens
        if isinstance(text_a, str)
        else tuple(t for t in text_a if t)
    )
    tokens_b = (
        tokenize_product(text_b).tokens
        if isinstance(text_b, str)
        else tuple(t for t in text_b if t)
    )
    if not tokens_a or not tokens_b:
        return 0.0
    if set(tokens_a) == set(tokens_b):
        return 1.0

    if use_rapidfuzz and _rapidfuzz_fuzz is not None:
        joined_a = " ".join(tokens_a)
        joined_b = " ".join(tokens_b)
        rf_set = float(_rapidfuzz_fuzz.token_set_ratio(joined_a, joined_b)) / 100.0
        rf_sort = float(_rapidfuzz_fuzz.token_sort_ratio(joined_a, joined_b)) / 100.0
        return min(1.0, max(0.0, 0.35 * rf_set + 0.65 * rf_sort))

    return _pure_python_token_set_similarity(tokens_a, tokens_b)


def _normalize_ean(value: str | None) -> str | None:
    if not value:
        return None
    digits = re.sub(r"\s+", "", value.strip())
    return digits or None


def _brand_similarity(
    target_brand: str | None,
    offer_brand: str | None,
    offer_title_tokens: tuple[str, ...],
) -> tuple[float, bool, bool]:
    """Return (brand_score, brand_matched, target_has_brand)."""
    if not target_brand or not target_brand.strip():
        return 1.0, True, False

    t_tokens = tuple(re.findall(r"[a-z0-9]+", normalize_text(target_brand)))
    if not t_tokens:
        return 1.0, True, False
    t_set = set(t_tokens)

    if offer_brand and offer_brand.strip():
        o_tokens = tuple(re.findall(r"[a-z0-9]+", normalize_text(offer_brand)))
        o_set = set(o_tokens)
        if t_set == o_set:
            return 1.0, True, True
        if t_set <= o_set or o_set <= t_set:
            # Handle e.g. "Sonora" vs "Arroz Sonora" or "Bonaropa" vs "Bonaropa Baby"
            overlap = len(t_set & o_set) / max(len(t_set), len(o_set))
            return max(0.80, overlap), True, True
        sim = _pure_python_token_set_similarity(t_tokens, o_tokens)
        return sim, sim >= 0.85, True

    # Offer.brand omitted (e.g. Magento/Vaquita search title): infer from title tokens.
    title_set = set(offer_title_tokens)
    if t_set <= title_set:
        return 1.0, True, True
    if t_set & title_set:
        ratio = len(t_set & title_set) / len(t_set)
        return ratio, ratio >= 0.85, True
    return 0.0, False, True


def _pack_compatibility(
    target_pack: PackSpec | None,
    offer_pack: PackSpec | None,
) -> tuple[float, bool, bool]:
    """Return (pack_size_score, same_size, has_target_pack)."""
    if target_pack is None:
        return 1.0, True, False
    if offer_pack is None:
        return 0.25, False, True
    if target_pack.norm_unit != offer_pack.norm_unit:
        return 0.0, False, True

    lo = min(target_pack.base_amount, offer_pack.base_amount)
    hi = max(target_pack.base_amount, offer_pack.base_amount)
    ratio = lo / hi if hi > 0 else 0.0
    if ratio >= 0.95:
        return 1.0, True, True
    if ratio >= 0.80:
        return ratio, False, True
    if ratio >= 0.65:
        return ratio * 0.70, False, True
    return ratio * 0.40, False, True


def _has_incompatible_attributes(attrs_a: frozenset[str], attrs_b: frozenset[str]) -> bool:
    for left, right in _INCOMPATIBLE_ATTR_PAIRS:
        if (left in attrs_a and right in attrs_b and left not in attrs_b) or (
            right in attrs_a and left in attrs_b and right not in attrs_b
        ):
            return True
    dims_a = {a for a in attrs_a if a.startswith("dim:")}
    dims_b = {a for a in attrs_b if a.startswith("dim:")}
    return bool(dims_a and dims_b and dims_a.isdisjoint(dims_b))


def _variant_compatibility(
    target_tokens: ProductTokens,
    offer_tokens: ProductTokens,
) -> tuple[float, bool, bool]:
    """Return (variant_score, has_target_variant, incompatible_attributes)."""
    t_attrs = target_tokens.attributes
    o_attrs = offer_tokens.attributes
    if _has_incompatible_attributes(t_attrs, o_attrs):
        return 0.0, bool(t_attrs), True

    if not t_attrs:
        return 1.0, False, False

    if not o_attrs:
        return 0.25, True, False

    overlap = len(t_attrs & o_attrs)
    if t_attrs <= o_attrs:
        # Penalize unexpected extra variant attributes lightly
        extra = len(o_attrs - t_attrs)
        return max(0.75, 1.0 - 0.08 * extra), True, False
    union = len(t_attrs | o_attrs)
    return (overlap / union) if union else 0.0, True, False


def _pack_band_status(
    target_pack: PackSpec | None,
    offer_pack: PackSpec | None,
    *,
    min_ratio: float = 0.50,
    max_ratio: float = 1.50,
) -> tuple[bool, float]:
    """Return (in_band, closeness) checking if offer_pack stays near typical target_pack."""
    if target_pack is None:
        return True, 1.0
    if offer_pack is None or target_pack.norm_unit != offer_pack.norm_unit:
        return False, 0.0
    if target_pack.base_amount <= 0 or offer_pack.base_amount <= 0:
        return False, 0.0
    ratio = offer_pack.base_amount / target_pack.base_amount
    closeness = min(ratio, 1.0 / ratio)
    in_band = min_ratio <= ratio <= max_ratio
    return in_band, closeness


def _matches_required_attributes(
    required: Sequence[str],
    offer: Offer,
    offer_toks: ProductTokens,
) -> bool:
    """Return True if offer satisfies all hard required attribute constraints."""
    if not required:
        return True
    norm_offer_name = normalize_text(offer.name)
    compact_offer_name = re.sub(r"\s+", "", norm_offer_name)
    offer_tokens_set = set(offer_toks.tokens)
    for req in required:
        raw_req = req.strip().lower()
        if raw_req in offer_toks.attributes:
            continue
        req_dims = extract_dimensions(req)
        if req_dims and req_dims <= offer_toks.attributes:
            continue
        req_extracted = extract_attributes(req)
        if req_extracted and req_extracted <= offer_toks.attributes:
            continue
        clean_req = normalize_text(req)
        if not clean_req:
            continue
        canonical_req = clean_req.replace(" ", "_")
        if canonical_req in offer_toks.attributes or clean_req in offer_tokens_set:
            continue
        if re.search(rf"\b{re.escape(clean_req)}\b", norm_offer_name):
            continue
        compact_req = re.sub(r"\s+", "", clean_req)
        if compact_req and "x" in compact_req and compact_req in compact_offer_name:
            continue
        return False
    return True


def _size_diversity_bucket(
    offer: Offer,
) -> tuple[tuple[str, ...], tuple[str, ...], str | None]:
    attrs = extract_attributes(offer.name)
    dims = tuple(sorted(a for a in attrs if a.startswith("dim:")))
    usages = tuple(sorted(a for a in attrs if a.startswith("uso_")))
    pack = (
        parse_pack_optional(f"{offer.pack_qty:g} {offer.pack_unit}")
        if offer.pack_qty is not None and offer.pack_unit
        else parse_pack_optional(offer.name)
    )
    pack_key = f"{pack.norm_unit}:{pack.base_amount:g}" if pack is not None else None
    return (dims, usages, pack_key)


def _offers_vary_greatly_in_size(
    demand: Demand,
    grocy_product: GrocyProduct | None,
    viable_offers: Sequence[tuple[Offer, MatchScoreBreakdown]],
    extra_req_attrs: Sequence[str] = (),
) -> bool:
    """Return True when offers span distinct dimensions, usage types, or >=2x pack sizes."""
    if len(viable_offers) < 2:
        return False
    if _infer_target_pack(demand, grocy_product) is not None:
        return False

    target_reqs = (
        *demand.required_attributes,
        *(grocy_product.required_attributes if grocy_product is not None else ()),
        *extra_req_attrs,
    )
    target_text = " ".join(
        p
        for p in (
            grocy_product.name if grocy_product is not None else demand.raw_text,
            grocy_product.variant if grocy_product is not None and grocy_product.variant else "",
            grocy_product.size_text
            if grocy_product is not None and grocy_product.size_text
            else "",
            *target_reqs,
        )
        if p
    )
    target_attrs = extract_attributes(target_text) | {
        r.strip().lower() for r in target_reqs if r.strip()
    }
    if any(
        attr.startswith(("dim:", "uso_", "tam_"))
        for attr in target_attrs
    ):
        return False
    if extract_dimensions(demand.raw_text):
        return False

    distinct_dims: set[str] = set()
    distinct_usages: set[str] = set()
    has_special_usage = False
    has_no_special_usage = False
    norm_bases_by_unit: dict[str, list[float]] = defaultdict(list)

    for offer, _bd in viable_offers:
        attrs = extract_attributes(offer.name)
        dims = {a for a in attrs if a.startswith("dim:")}
        usages = {a for a in attrs if a.startswith("uso_")}
        distinct_dims.update(dims)
        distinct_usages.update(usages)
        if usages & {"uso_papelera", "uso_mascota"}:
            has_special_usage = True
        else:
            has_no_special_usage = True
        pack = (
            parse_pack_optional(f"{offer.pack_qty:g} {offer.pack_unit}")
            if offer.pack_qty is not None and offer.pack_unit
            else parse_pack_optional(offer.name)
        )
        if pack is not None and pack.base_amount > 0:
            norm_bases_by_unit[pack.norm_unit].append(pack.base_amount)

    if len(distinct_dims) >= 2 or len(distinct_usages) >= 2:
        return True
    if has_special_usage and has_no_special_usage:
        return True
    return any(
        len(amounts) >= 2 and (max(amounts) / min(amounts)) >= 2.0
        for amounts in norm_bases_by_unit.values()
    )


def _select_diverse_size_candidates(
    viable_offers: Sequence[tuple[Offer, MatchScoreBreakdown]],
    max_count: int,
) -> list[tuple[Offer, MatchScoreBreakdown]]:
    ordered = sorted(
        viable_offers,
        key=lambda item: (
            item[0].unit_price_norm if item[0].unit_price_norm is not None else item[0].price,
            item[0].price,
            -item[1].total,
            item[0].sku,
        ),
    )
    selected: list[tuple[Offer, MatchScoreBreakdown]] = []
    seen_buckets: set[tuple[tuple[str, ...], tuple[str, ...], str | None]] = set()
    used_skus: set[str] = set()

    for offer, bd in ordered:
        bucket = _size_diversity_bucket(offer)
        if bucket not in seen_buckets:
            seen_buckets.add(bucket)
            selected.append((offer, bd))
            used_skus.add(offer.sku)
            if len(selected) >= max_count:
                return selected

    for offer, bd in ordered:
        if offer.sku not in used_skus:
            selected.append((offer, bd))
            used_skus.add(offer.sku)
            if len(selected) >= max_count:
                break
    selected.sort(
        key=lambda item: (
            0 if item[0].unit_price_norm is not None else 1,
            item[0].unit_price_norm if item[0].unit_price_norm is not None else item[0].price,
            item[0].price,
            -item[1].total,
            item[0].sku,
        )
    )
    return selected


def _infer_target_pack(demand: Demand, grocy_product: GrocyProduct | None) -> PackSpec | None:
    spec = parse_pack_optional(demand.raw_text)
    if spec is not None:
        return spec
    if demand.preferred_pack_size:
        spec = parse_pack_optional(demand.preferred_pack_size)
        if spec is not None:
            return spec
    if grocy_product is not None and grocy_product.size_text:
        spec = parse_pack_optional(grocy_product.size_text)
        if spec is not None:
            return spec
    if demand.unit:
        spec = parse_pack_optional(f"{demand.qty:g} {demand.unit}")
        if spec is not None:
            return spec
    if grocy_product is not None:
        return parse_pack_optional(grocy_product.name)
    return None


def _extract_product_head_noun(tokens: ProductTokens) -> str | None:
    for tok in tokens.core_tokens:
        if tok in _GENERIC_HEAD_TOKENS:
            continue
        if tok in tokens.attributes:
            continue
        return tok
    return tokens.core_tokens[0] if tokens.core_tokens else None


def score_offer_match(
    demand: Demand,
    offer: Offer,
    *,
    grocy_product: GrocyProduct | None = None,
    config: MatcherConfig | None = None,
) -> MatchScoreBreakdown:
    """Compute Stage 3 weighted attribute match breakdown between a Demand and an Offer."""
    cfg = config or MatcherConfig()
    policy = resolve_brand_policy(grocy_product, demand)
    req_attrs = demand.required_attributes or (
        grocy_product.required_attributes if grocy_product is not None else ()
    )
    brand_for_similarity = (
        None
        if policy == "brand_agnostic"
        else (grocy_product.brand if grocy_product is not None else None)
    )
    tok_target_brand = grocy_product.brand if grocy_product is not None else None

    if grocy_product is not None:
        parts = [grocy_product.search_query or grocy_product.name]
        if grocy_product.variant and not (policy == "brand_agnostic" and req_attrs):
            parts.append(grocy_product.variant)
        if req_attrs:
            parts.extend(req_attrs)
        if parse_pack_optional(demand.raw_text) is not None:
            parts.append(demand.raw_text)
        elif demand.preferred_pack_size:
            parts.append(demand.preferred_pack_size)
        elif grocy_product.size_text:
            parts.append(grocy_product.size_text)
        target_text = " ".join(parts)
    else:
        parts = [demand.raw_text]
        if req_attrs:
            parts.extend(req_attrs)
        if parse_pack_optional(demand.raw_text) is None and demand.preferred_pack_size:
            parts.append(demand.preferred_pack_size)
        target_text = " ".join(parts)

    target_toks = tokenize_product(target_text, brand=tok_target_brand)
    extra_attrs = extract_attributes(demand.raw_text)
    if grocy_product is not None:
        extra_attrs = extra_attrs | extract_attributes(grocy_product.name)
    if extra_attrs:
        target_toks = replace(
            target_toks,
            attributes=target_toks.attributes | extra_attrs,
        )
    offer_brand_for_tok = offer.brand or tok_target_brand
    offer_toks = tokenize_product(offer.name, brand=offer_brand_for_tok)

    brand_score, brand_matched, has_target_brand = _brand_similarity(
        brand_for_similarity,
        offer.brand,
        offer_toks.tokens,
    )

    # Compare core tokens (brand + pack stripped) when target brand is known, or full tokens.
    cmp_target = target_toks.core_tokens if target_toks.core_tokens else target_toks.tokens
    cmp_offer = offer_toks.core_tokens if offer_toks.core_tokens else offer_toks.tokens
    tok_score = token_set_similarity(
        cmp_target,
        cmp_offer,
        use_rapidfuzz=cfg.use_rapidfuzz,
    )

    variant_score, has_target_variant, incompatible_attrs = _variant_compatibility(
        target_toks,
        offer_toks,
    )
    req_attrs_matched = _matches_required_attributes(req_attrs, offer, offer_toks)
    if not req_attrs_matched:
        incompatible_attrs = True

    target_pack = _infer_target_pack(demand, grocy_product)
    offer_pack = (
        parse_pack_optional(f"{offer.pack_qty:g} {offer.pack_unit}")
        if offer.pack_qty is not None and offer.pack_unit
        else offer_toks.pack
    )
    pack_score, same_size, has_target_pack = _pack_compatibility(target_pack, offer_pack)
    in_band = True
    if policy == "brand_agnostic" and has_target_pack:
        in_band, closeness = _pack_band_status(target_pack, offer_pack)
        if in_band:
            same_size = True
            pack_score = max(pack_score, closeness)
        else:
            same_size = False
            pack_score = min(pack_score, 0.35)

    w_brand = cfg.weight_brand if has_target_brand else 0.0
    w_tok = cfg.weight_token_set
    w_var = cfg.weight_variant if has_target_variant else 0.0
    w_pack = cfg.weight_pack_size if has_target_pack else 0.0

    weight_sum = w_brand + w_tok + w_var + w_pack
    weighted = (
        w_brand * brand_score
        + w_tok * tok_score
        + w_var * variant_score
        + w_pack * pack_score
    ) / weight_sum

    if not req_attrs_matched:
        weighted = min(weighted, min(0.45, max(0.0, cfg.ask_owner - 0.10)))
    elif incompatible_attrs:
        weighted = min(weighted, min(0.55, max(0.0, cfg.ask_owner - 0.05)))

    product_lock = resolve_product_lock(grocy_product, demand)
    if product_lock in ("type_locked", "sku_locked"):
        target_formats = {a for a in target_toks.attributes if a.startswith("formato_")}
        if target_formats and not (target_formats <= offer_toks.attributes):
            req_attrs_matched = False
            incompatible_attrs = True
            weighted = min(weighted, min(0.45, max(0.0, cfg.ask_owner - 0.10)))
        if (
            target_pack is not None
            and offer_pack is not None
            and target_pack.norm_unit != offer_pack.norm_unit
        ):
            req_attrs_matched = False
            incompatible_attrs = True
            weighted = min(weighted, min(0.45, max(0.0, cfg.ask_owner - 0.10)))

    # Product head-noun mismatch guard (e.g., "leche" vs "alimento para perro con leche")
    t_head = _extract_product_head_noun(target_toks)
    o_head = _extract_product_head_noun(offer_toks)
    if (
        t_head
        and o_head
        and t_head != o_head
        and o_head not in target_toks.core_tokens
        and t_head not in offer_toks.core_tokens[:2]
    ):
        weighted = min(weighted, 0.45)

    if not brand_matched:
        level: MatchLevel = "substitute"
    elif same_size:
        level = "same_brand_variant"
    else:
        level = "same_brand_other_size"

    return MatchScoreBreakdown(
        total=round(min(1.0, max(0.0, weighted)), 6),
        brand_score=round(brand_score, 6),
        token_set_score=round(tok_score, 6),
        variant_score=round(variant_score, 6),
        pack_size_score=round(pack_score, 6),
        brand_matched=brand_matched,
        same_size=same_size,
        level=level,
        in_band=in_band,
        req_attrs_matched=req_attrs_matched,
        incompatible_attrs=incompatible_attrs,
    )


def propose_grocy_product(
    demand: Demand,
    *,
    best_offer: Offer | None = None,
) -> ProposedGrocyProduct:
    """Construct a structured ProposedGrocyProduct for owner confirmation (§7)."""
    source_text = best_offer.name if best_offer is not None else demand.raw_text
    brand = best_offer.brand if best_offer is not None and best_offer.brand else None
    tokens = tokenize_product(source_text, brand=brand)

    variant_parts = sorted(tokens.attributes)
    variant = " ".join(variant_parts) if variant_parts else None

    size_text: str | None = None
    if tokens.pack is not None:
        size_text = tokens.pack.raw_text
    elif demand.unit:
        size_text = f"{demand.qty:g} {demand.unit}"

    clean_name_tokens = [
        tok for tok in tokens.core_tokens if tok not in tokens.attributes
    ] or list(tokens.core_tokens)
    proposed_name = " ".join(w.capitalize() for w in clean_name_tokens) or demand.raw_text.strip()

    return ProposedGrocyProduct(
        name=proposed_name,
        brand=brand,
        variant=variant,
        size_text=size_text,
        barcode=_normalize_ean(best_offer.ean) if best_offer is not None else None,
        demand_id=demand.request_item_id,
    )


def _lookup_active_mappings(
    grocy_product_id: int | None,
    merchant_id: str,
    sku_map_store: SkuMapStore | None,
    sku_mappings: Sequence[SkuMapping],
) -> list[SkuMapping]:
    if grocy_product_id is None:
        return []
    found: list[SkuMapping] = []
    if sku_map_store is not None:
        stored = sku_map_store.get_active_mapping(grocy_product_id, merchant_id)
        if stored is not None and stored.active:
            found.append(stored)
        for m in sku_map_store.list_active_mappings(grocy_product_id):
            if m.merchant_id == merchant_id and m.active and m not in found:
                found.append(m)
    for m in sku_mappings:
        if (
            m.grocy_product_id == grocy_product_id
            and m.merchant_id == merchant_id
            and m.active
            and m not in found
        ):
            found.append(m)
    return found


def _is_substitution_eligible(
    demand: Demand,
    grocy_product: GrocyProduct | None,
    offer: Offer,
    breakdown: MatchScoreBreakdown,
    config: MatcherConfig,
) -> bool:
    target_text = (
        (grocy_product.search_query or grocy_product.name)
        if grocy_product is not None
        else demand.raw_text
    )
    target_brand = grocy_product.brand if grocy_product is not None else None
    target_toks = tokenize_product(target_text, brand=target_brand)
    extra_attrs = extract_attributes(demand.raw_text)
    if grocy_product is not None:
        extra_attrs = extra_attrs | extract_attributes(grocy_product.name)
    if extra_attrs:
        target_toks = replace(target_toks, attributes=target_toks.attributes | extra_attrs)
    offer_toks = tokenize_product(offer.name, brand=offer.brand or target_brand)

    if _has_incompatible_attributes(target_toks.attributes, offer_toks.attributes):
        return False

    target_pack = _infer_target_pack(demand, grocy_product)
    offer_pack = (
        parse_pack_optional(f"{offer.pack_qty:g} {offer.pack_unit}")
        if offer.pack_qty is not None and offer.pack_unit
        else offer_toks.pack
    )
    if (
        target_pack is not None
        and offer_pack is not None
        and target_pack.norm_unit != offer_pack.norm_unit
    ):
        return False

    t_head = _extract_product_head_noun(target_toks)
    o_head = _extract_product_head_noun(offer_toks)
    if t_head and o_head and t_head != o_head and t_head not in offer_toks.core_tokens:
        return False

    return breakdown.token_set_score >= config.substitution_min_similarity


def _ensure_unit_price(offer: Offer) -> Offer:
    if offer.unit_price_norm is not None and offer.norm_unit is not None:
        return offer
    return normalize_offer(offer)


async def _llm_filter_candidates(
    candidates: Sequence[tuple[Offer, MatchScoreBreakdown]],
    *,
    demand: Demand,
    grocy_product: GrocyProduct | None,
    llm_assistant: LocalLlmAssistant | None,
    max_checks: int,
    allow_auto: bool,
) -> tuple[list[tuple[Offer, MatchScoreBreakdown]], list[tuple[Offer, MatchScoreBreakdown]]]:
    """Run bounded local LLM semantic checks on unmapped candidate offers.

    Returns ``(kept_auto_or_valid, demoted_to_ask)``. Never lets the LLM override
    deterministic brand/type/SKU locks; rejects clear mismatches cleanly.
    """
    if llm_assistant is None or not candidates:
        return list(candidates), []
    kept: list[tuple[Offer, MatchScoreBreakdown]] = []
    demoted: list[tuple[Offer, MatchScoreBreakdown]] = []
    for idx, (offer, bd) in enumerate(candidates):
        if idx >= max_checks:
            kept.append((offer, bd))
            continue
        verdict_res = await llm_assistant.check_offer_match(
            demand,
            offer,
            grocy_product=grocy_product,
            score_total=bd.total,
        )
        if verdict_res is None or verdict_res.verdict == "accept":
            kept.append((offer, bd))
        elif verdict_res.verdict == "ask_owner":
            if allow_auto:
                demoted.append((offer, bd))
            else:
                kept.append((offer, bd))
        # verdict == "reject" drops the candidate completely
    return kept, demoted


async def match_demand(
    demand: Demand,
    offers: Sequence[Offer],
    *,
    grocy_product: GrocyProduct | None = None,
    sku_map_store: SkuMapStore | None = None,
    sku_mappings: Sequence[SkuMapping] = (),
    dialog: UserDialogChannel | None = None,
    config: MatcherConfig | None = None,
    now: datetime | None = None,
    llm_assistant: LocalLlmAssistant | None = None,
) -> DemandMatchResult:
    """Execute the 4-stage deterministic matching pipeline per merchant (§7, AC-8)."""
    cfg = config or MatcherConfig()
    ts = now or datetime.now(tz=UTC)
    grocy_id = grocy_product.id if grocy_product is not None else demand.grocy_product_id
    policy = resolve_brand_policy(grocy_product, demand)
    product_lock = resolve_product_lock(grocy_product, demand)
    effective_brand_lock = demand.brand_lock or (policy == "brand_locked")
    allow_subs = (
        False
        if effective_brand_lock or product_lock == "sku_locked"
        else demand.allow_substitutes
        and (grocy_product.allow_substitutes if grocy_product is not None else True)
    )

    offers_by_merchant: dict[str, list[Offer]] = defaultdict(list)
    for offer in offers:
        offers_by_merchant[offer.merchant_id].append(_ensure_unit_price(offer))

    matches: list[Match] = []
    decisions: list[SkuMapDecision] = []
    pending_qids: list[str] = []
    needs_confirmation = False

    target_eans: set[str] = set()
    if grocy_product is not None:
        for b in grocy_product.barcodes:
            norm_b = _normalize_ean(b)
            if norm_b:
                target_eans.add(norm_b)

    best_overall_offer: Offer | None = None
    best_overall_score = -1.0
    propagated_req_attrs: list[str] = []

    for merchant_id in sorted(offers_by_merchant):
        effective_demand = (
            replace(
                demand,
                required_attributes=tuple(
                    dict.fromkeys((*demand.required_attributes, *propagated_req_attrs))
                ),
            )
            if propagated_req_attrs
            else demand
        )
        m_offers = sorted(offers_by_merchant[merchant_id], key=lambda o: (o.sku, o.name))

        # For brand-preferred/locked items, Stage 1 & 2 exact matches short-circuit.
        # For brand-agnostic items, skip early short-circuit so cheaper peer brands compete.
        if policy != "brand_agnostic":
            # Stage 1: Confirmed active mapping in sku_map -> exact_sku, score=1.0, auto=True
            active_mappings = _lookup_active_mappings(
                grocy_id, merchant_id, sku_map_store, sku_mappings
            )
            mapped_skus = {m.sku for m in active_mappings}
            stage1_hits = [o for o in m_offers if o.sku in mapped_skus]
            if stage1_hits:
                for hit in stage1_hits:
                    matches.append(
                        Match(
                            demand_id=demand.request_item_id,
                            offer=hit,
                            level="exact_sku",
                            score=1.0,
                            auto=True,
                        )
                    )
                continue

            # Stage 2: EAN/barcode exact match -> level="ean", score=1.0, auto=True
            if target_eans:
                stage2_hits = [
                    o for o in m_offers if (_normalize_ean(o.ean) or "") in target_eans
                ]
                if stage2_hits:
                    for hit in stage2_hits:
                        matches.append(
                            Match(
                                demand_id=demand.request_item_id,
                                offer=hit,
                                level="ean",
                                score=1.0,
                                auto=True,
                            )
                        )
                    continue

        # Stage 3: Attribute match (brand + token-set + variant + pack-size)
        scored: list[tuple[Offer, MatchScoreBreakdown]] = []
        for offer in m_offers:
            bd = score_offer_match(
                effective_demand, offer, grocy_product=grocy_product, config=cfg
            )
            if bd.total >= cfg.ask_owner and bd.total > best_overall_score:
                best_overall_score = bd.total
                best_overall_offer = offer
            if not bd.req_attrs_matched:
                continue
            if effective_brand_lock and not bd.brand_matched:
                continue
            scored.append((offer, bd))

        viable_scored = [
            (offer, bd)
            for offer, bd in scored
            if bd.total >= cfg.ask_owner and not bd.incompatible_attrs
        ]
        rejected_skus: set[str] = set()
        size_rejected = False
        if _offers_vary_greatly_in_size(
            effective_demand, grocy_product, viable_scored, propagated_req_attrs
        ):
            top_size_candidates = _select_diverse_size_candidates(
                viable_scored, cfg.max_candidates_to_ask
            )
            size_qid = f"size_disambig:{demand.request_item_id}:{merchant_id}"
            if dialog is None:
                needs_confirmation = True
                pending_qids.append(size_qid)
                top_offer, top_bd = top_size_candidates[0]
                matches.append(
                    Match(
                        demand_id=demand.request_item_id,
                        offer=top_offer,
                        level=top_bd.level,
                        score=top_bd.total,
                        auto=False,
                    )
                )
                continue
            size_options = [
                Option(
                    id=offer.sku,
                    label=f"{offer.name} ({format_offer_price(offer)})",
                )
                for offer, _bd in top_size_candidates
            ]
            size_options.append(Option(id="__none__", label="Ninguno / Buscar otro"))
            target_label = grocy_product.name if grocy_product is not None else demand.raw_text
            size_ans = await dialog.ask_choice(
                size_qid,
                f"'{target_label}' tiene varios tamaños/tipos en {merchant_id}. ¿Cuál prefieres?",
                size_options,
                cfg.ask_timeout_s,
                None,
            )
            if size_ans.timed_out or size_ans.value is None:
                needs_confirmation = True
                pending_qids.append(size_qid)
                top_offer, top_bd = top_size_candidates[0]
                matches.append(
                    Match(
                        demand_id=demand.request_item_id,
                        offer=top_offer,
                        level=top_bd.level,
                        score=top_bd.total,
                        auto=False,
                    )
                )
                continue
            if size_ans.value == "__none__":
                size_rejected = True
                rejected_skus.update(o.sku for o, _ in top_size_candidates)
            else:
                chosen_size = next(
                    ((o, bd) for o, bd in top_size_candidates if o.sku == size_ans.value),
                    None,
                )
                if chosen_size is not None:
                    chosen_offer, chosen_bd = chosen_size
                    decisions.append(
                        SkuMapDecision(
                            demand_id=demand.request_item_id,
                            grocy_product_id=grocy_id,
                            merchant_id=merchant_id,
                            sku=chosen_offer.sku,
                            level=chosen_bd.level,
                            score=chosen_bd.total,
                            confirmed_by="owner",
                            confirmed_at=ts,
                            question_id=size_qid,
                            offer=chosen_offer,
                        )
                    )
                    if sku_map_store is not None and grocy_id is not None:
                        sku_map_store.save_mapping(
                            SkuMapping(
                                grocy_product_id=grocy_id,
                                merchant_id=merchant_id,
                                sku=chosen_offer.sku,
                                level=chosen_bd.level,
                                confirmed_by="owner",
                                confirmed_at=ts,
                                active=True,
                                score=chosen_bd.total,
                            )
                        )
                    matches.append(
                        Match(
                            demand_id=demand.request_item_id,
                            offer=chosen_offer,
                            level=chosen_bd.level,
                            score=chosen_bd.total,
                            auto=True,
                        )
                    )
                    chosen_attrs = extract_attributes(chosen_offer.name)
                    for attr in sorted(chosen_attrs):
                        if attr.startswith("dim:"):
                            propagated_req_attrs.append(attr.removeprefix("dim:"))
                        elif attr.startswith("uso_"):
                            propagated_req_attrs.append(USO_SEARCH_WORDS.get(attr, attr))
                    continue

        if policy == "brand_agnostic" and product_lock != "sku_locked" and not size_rejected:
            scored.sort(
                key=lambda item: (
                    0 if item[1].in_band else 1,
                    item[0].unit_price_norm
                    if item[0].unit_price_norm is not None
                    else item[0].price,
                    -item[1].pack_size_score,
                    -item[1].total,
                    item[0].sku,
                )
            )
            valid_agnostic = [
                (offer, bd)
                for offer, bd in scored
                if bd.total >= cfg.ask_owner and not bd.incompatible_attrs
            ]
            in_band_hits = [
                (offer, bd)
                for offer, bd in valid_agnostic
                if bd.in_band and bd.level == "same_brand_variant"
            ]
            agnostic_hits = in_band_hits or valid_agnostic
            agnostic_demoted: list[tuple[Offer, MatchScoreBreakdown]] = []
            if agnostic_hits and llm_assistant is not None:
                agnostic_hits, agnostic_demoted = await _llm_filter_candidates(
                    agnostic_hits,
                    demand=effective_demand,
                    grocy_product=grocy_product,
                    llm_assistant=llm_assistant,
                    max_checks=max(3, cfg.max_candidates_to_ask),
                    allow_auto=True,
                )
            if agnostic_hits:
                for offer, bd in agnostic_hits:
                    matches.append(
                        Match(
                            demand_id=demand.request_item_id,
                            offer=offer,
                            level=bd.level,
                            score=bd.total,
                            auto=True,
                        )
                    )
                continue
        else:
            agnostic_demoted = []

        scored.sort(
            key=lambda item: (
                -item[1].total,
                item[0].unit_price_norm if item[0].unit_price_norm is not None else item[0].price,
                item[0].sku,
            )
        )

        auto_hits = (
            []
            if size_rejected or product_lock == "sku_locked"
            else [
                (offer, bd)
                for offer, bd in scored
                if bd.total >= cfg.auto_accept
                and not bd.incompatible_attrs
                and (bd.level != "substitute" or (allow_subs and not effective_brand_lock))
            ]
        )
        llm_demoted_auto: list[tuple[Offer, MatchScoreBreakdown]] = list(agnostic_demoted)
        if auto_hits and llm_assistant is not None:
            auto_hits, extra_demoted = await _llm_filter_candidates(
                auto_hits,
                demand=effective_demand,
                grocy_product=grocy_product,
                llm_assistant=llm_assistant,
                max_checks=max(3, cfg.max_candidates_to_ask),
                allow_auto=True,
            )
            llm_demoted_auto.extend(extra_demoted)
        if auto_hits:
            for offer, bd in auto_hits:
                matches.append(
                    Match(
                        demand_id=demand.request_item_id,
                        offer=offer,
                        level=bd.level,
                        score=bd.total,
                        auto=True,
                    )
                )
            continue

        ask_band = (
            []
            if size_rejected
            else [
                (offer, bd)
                for offer, bd in scored
                if not bd.incompatible_attrs
                and bd.brand_matched
                and (
                    bd.total >= cfg.ask_owner
                    if product_lock == "sku_locked"
                    else cfg.ask_owner <= bd.total < cfg.auto_accept
                )
            ]
        )
        seen_ask_skus = {o.sku for o, _ in ask_band}
        for dem_offer, dem_bd in llm_demoted_auto:
            if dem_offer.sku not in seen_ask_skus:
                ask_band.append((dem_offer, dem_bd))
                seen_ask_skus.add(dem_offer.sku)
        ask_band.sort(
            key=lambda item: (
                0 if item[0].unit_price_norm is not None else 1,
                item[0].unit_price_norm if item[0].unit_price_norm is not None else item[0].price,
                item[0].price,
                -item[1].total,
                item[0].sku,
            )
        )
        if ask_band and llm_assistant is not None:
            demoted_skus = {o.sku for o, _ in llm_demoted_auto}
            to_check = [(o, bd) for o, bd in ask_band if o.sku not in demoted_skus]
            kept_unchecked, _ = await _llm_filter_candidates(
                to_check,
                demand=effective_demand,
                grocy_product=grocy_product,
                llm_assistant=llm_assistant,
                max_checks=max(3, cfg.max_candidates_to_ask),
                allow_auto=False,
            )
            kept_skus = {o.sku for o, _ in kept_unchecked} | demoted_skus
            ask_band = [(o, bd) for o, bd in ask_band if o.sku in kept_skus]
        owner_rejected = size_rejected
        ask_unconfirmed_top: tuple[Offer, MatchScoreBreakdown] | None = None
        if ask_band:
            top_candidates = ask_band[: cfg.max_candidates_to_ask]
            question_id = (
                f"sku_map:{grocy_id}:{merchant_id}"
                if grocy_id is not None
                else f"sku_map:demand:{demand.request_item_id}:{merchant_id}"
            )
            if dialog is None:
                needs_confirmation = True
                pending_qids.append(question_id)
                ask_unconfirmed_top = top_candidates[0]
            else:
                options = [
                    Option(
                        id=offer.sku,
                        label=f"{offer.name} ({format_offer_price(offer)})",
                    )
                    for offer, _bd in top_candidates
                ]
                options.append(Option(id="__none__", label="Ninguno / Buscar sustituto"))
                target_label = grocy_product.name if grocy_product is not None else demand.raw_text
                answer = await dialog.ask_choice(
                    question_id,
                    f"Confirmar producto para '{target_label}' en {merchant_id}:",
                    options,
                    cfg.ask_timeout_s,
                    None,
                )
                if answer.timed_out or answer.value is None:
                    needs_confirmation = True
                    pending_qids.append(question_id)
                    ask_unconfirmed_top = top_candidates[0]
                elif answer.value == "__none__":
                    owner_rejected = True
                else:
                    chosen = next(
                        ((o, bd) for o, bd in top_candidates if o.sku == answer.value),
                        None,
                    )
                    if chosen is not None:
                        chosen_offer, chosen_bd = chosen
                        decision = SkuMapDecision(
                            demand_id=demand.request_item_id,
                            grocy_product_id=grocy_id,
                            merchant_id=merchant_id,
                            sku=chosen_offer.sku,
                            level=chosen_bd.level,
                            score=chosen_bd.total,
                            confirmed_by="owner",
                            confirmed_at=ts,
                            question_id=question_id,
                            offer=chosen_offer,
                        )
                        decisions.append(decision)
                        if sku_map_store is not None and grocy_id is not None:
                            sku_map_store.save_mapping(
                                SkuMapping(
                                    grocy_product_id=grocy_id,
                                    merchant_id=merchant_id,
                                    sku=chosen_offer.sku,
                                    level=chosen_bd.level,
                                    confirmed_by="owner",
                                    confirmed_at=ts,
                                    active=True,
                                    score=chosen_bd.total,
                                )
                            )
                        matches.append(
                            Match(
                                demand_id=demand.request_item_id,
                                offer=chosen_offer,
                                level=chosen_bd.level,
                                score=chosen_bd.total,
                                auto=True,
                            )
                        )
                        continue

        # Stage 4: Substitution search (only if allow_substitutes and not brand_lock)
        stage4_matches_added = False
        if allow_subs and not effective_brand_lock:
            subs: list[tuple[Offer, MatchScoreBreakdown]] = []
            for offer, bd in scored:
                if bd.incompatible_attrs:
                    continue
                if owner_rejected and offer.sku in (rejected_skus | {o.sku for o, _ in ask_band}):
                    continue
                if _is_substitution_eligible(effective_demand, grocy_product, offer, bd, cfg):
                    subs.append((offer, bd))
            if policy == "brand_agnostic":
                in_band_subs = [(o, bd) for o, bd in subs if bd.in_band]
                if in_band_subs:
                    subs = in_band_subs
            subs.sort(
                key=lambda item: (
                    item[0].unit_price_norm
                    if item[0].unit_price_norm is not None
                    else item[0].price,
                    -item[1].total,
                    item[0].merchant_id,
                    item[0].sku,
                )
            )
            if subs and llm_assistant is not None:
                subs, _ = await _llm_filter_candidates(
                    subs,
                    demand=effective_demand,
                    grocy_product=grocy_product,
                    llm_assistant=llm_assistant,
                    max_checks=max(3, cfg.max_candidates_to_ask),
                    allow_auto=False,
                )
            for offer, bd in subs:
                matches.append(
                    Match(
                        demand_id=demand.request_item_id,
                        offer=offer,
                        level="substitute",
                        score=bd.total,
                        auto=True,
                    )
                )
                stage4_matches_added = True

        if ask_unconfirmed_top is not None and not stage4_matches_added:
            top_offer, top_bd = ask_unconfirmed_top
            matches.append(
                Match(
                    demand_id=demand.request_item_id,
                    offer=top_offer,
                    level=top_bd.level,
                    score=top_bd.total,
                    auto=False,
                )
            )

    # Missing Grocy product proposal flow (§7): NEVER create silently.
    proposed: ProposedGrocyProduct | None = None
    grocy_approved = False
    if grocy_id is None and grocy_product is None:
        anchor_offer = matches[0].offer if matches else best_overall_offer
        proposed = propose_grocy_product(demand, best_offer=anchor_offer)
        if dialog is not None:
            create_qid = f"propose_grocy:{demand.request_item_id}"
            proposal_text = (
                f"No existe producto en Grocy para '{demand.raw_text}'. "
                f"¿Crear '{proposed.name}' (marca={proposed.brand or '-'}, "
                f"variante={proposed.variant or '-'}, tamaño={proposed.size_text or '-'}, "
                f"EAN={proposed.barcode or '-'})?"
            )
            ans = await dialog.ask_choice(
                create_qid,
                proposal_text,
                [
                    Option(id="create", label="Crear producto en Grocy"),
                    Option(id="skip", label="Omitir (no crear)"),
                ],
                cfg.ask_timeout_s,
                "skip",
            )
            grocy_approved = (not ans.timed_out) and (ans.value == "create")

    return DemandMatchResult(
        demand_id=demand.request_item_id,
        matches=tuple(matches),
        decisions=tuple(decisions),
        proposed_grocy_product=proposed,
        grocy_creation_approved=grocy_approved,
        needs_confirmation=needs_confirmation,
        pending_question_ids=tuple(pending_qids),
    )


def _offer_from_order_line(merchant_id: str, line: OrderLine, placed_at: datetime) -> Offer:
    offer = Offer(
        merchant_id=merchant_id,
        sku=line.sku,
        ean=line.ean,
        name=line.name,
        price=line.unit_price,
        observed_at=placed_at,
        seller=line.seller,
    )
    return normalize_offer(offer)


def _match_order_line_to_catalog(
    merchant_id: str,
    line: OrderLine,
    placed_at: datetime,
    catalog: Sequence[GrocyProduct],
    config: MatcherConfig,
) -> tuple[GrocyProduct | None, MatchLevel, float]:
    offer = _offer_from_order_line(merchant_id, line, placed_at)
    norm_line_ean = _normalize_ean(line.ean)

    if norm_line_ean:
        for product in catalog:
            if any(_normalize_ean(b) == norm_line_ean for b in product.barcodes):
                return product, "ean", 1.0

    best_product: GrocyProduct | None = None
    best_level: MatchLevel = "substitute"
    best_score = -1.0

    synthetic_demand = Demand(request_item_id=f"order:{merchant_id}:{line.sku}", raw_text=line.name)
    for product in catalog:
        bd = score_offer_match(synthetic_demand, offer, grocy_product=product, config=config)
        if bd.total > best_score:
            best_score = bd.total
            best_product = product
            best_level = bd.level

    return best_product, best_level, max(0.0, best_score)


async def bootstrap_from_orders(
    orders: Sequence[Order],
    catalog: Sequence[GrocyProduct],
    *,
    dialog: UserDialogChannel | None = None,
    sku_map_store: SkuMapStore | None = None,
    config: MatcherConfig | None = None,
    now: datetime | None = None,
    on_mapping: Callable[[SkuMapping], None] | None = None,
) -> BootstrapResult:
    """Mine historical Orders against Grocy catalog (WP3b).

    Auto-maps with `confirmed_by='order_history'` ONLY when score >= bootstrap_auto_threshold
    (default 0.92). Lower-confidence candidates in `[ask_owner, bootstrap_auto_threshold)` are
    queued and presented in batched low-friction confirmation prompts (up to `batch_size` items).
    """
    cfg = config or MatcherConfig()
    ts = now or datetime.now(tz=UTC)

    # Deduplicate by (merchant_id, sku), keeping the most recent order observation.
    latest_lines: dict[tuple[str, str], tuple[str, OrderLine, datetime]] = {}
    for order in sorted(orders, key=lambda o: (o.placed_at, o.merchant_id, o.external_id)):
        for line in order.lines:
            latest_lines[(order.merchant_id, line.sku)] = (
                order.external_id,
                line,
                order.placed_at,
            )

    auto_mapped: list[SkuMapping] = []
    owner_confirmed: list[SkuMapping] = []
    pending: list[BootstrapCandidate] = []
    unmatched: list[tuple[str, OrderLine]] = []
    batch_qids: list[str] = []

    def _record_mapping(mapping: SkuMapping) -> None:
        if sku_map_store is not None:
            sku_map_store.save_mapping(mapping)
        if on_mapping is not None:
            on_mapping(mapping)

    for (merchant_id, sku), (ext_id, line, placed_at) in sorted(latest_lines.items()):
        # Skip SKUs already actively mapped to any catalog product for this merchant.
        if sku_map_store is not None and any(
            m.sku == sku and m.merchant_id == merchant_id and m.active
            for p in catalog
            for m in sku_map_store.list_active_mappings(p.id)
        ):
            continue

        product, level, score = _match_order_line_to_catalog(
            merchant_id, line, placed_at, catalog, cfg
        )
        if product is None or score < cfg.ask_owner:
            unmatched.append((merchant_id, line))
            continue

        if score >= cfg.bootstrap_auto_threshold:
            mapping = SkuMapping(
                grocy_product_id=product.id,
                merchant_id=merchant_id,
                sku=sku,
                level=level,
                confirmed_by="order_history",
                confirmed_at=ts,
                active=True,
                score=score,
            )
            _record_mapping(mapping)
            auto_mapped.append(mapping)
        else:
            pending.append(
                BootstrapCandidate(
                    merchant_id=merchant_id,
                    order_external_id=ext_id,
                    line=line,
                    grocy_product=product,
                    level=level,
                    score=score,
                )
            )

    remaining_pending: list[BootstrapCandidate] = list(pending)
    if dialog is not None and pending:
        remaining_pending = []
        batch_size = cfg.bootstrap_batch_size
        for batch_idx in range(0, len(pending), batch_size):
            batch = pending[batch_idx : batch_idx + batch_size]
            qid = f"bootstrap_batch:{batch_idx // batch_size + 1}"
            batch_qids.append(qid)
            lines_summary = "\n".join(
                f"{i + 1}. [{cand.merchant_id}] {cand.line.name} -> "
                f"{cand.grocy_product.name} ({cand.score:.2f})"
                for i, cand in enumerate(batch)
            )
            prompt = (
                f"Confirmar mapeos sugeridos del historial ({len(batch)} ítems):\n"
                f"{lines_summary}"
            )
            ans = await dialog.ask_choice(
                qid,
                prompt,
                [
                    Option(id="confirm_all", label=f"Confirmar todos ({len(batch)})"),
                    Option(id="skip", label="Omitir lote"),
                ],
                cfg.ask_timeout_s,
                "skip",
            )
            if not ans.timed_out and ans.value == "confirm_all":
                for cand in batch:
                    mapping = SkuMapping(
                        grocy_product_id=cand.grocy_product.id,
                        merchant_id=cand.merchant_id,
                        sku=cand.line.sku,
                        level=cand.level,
                        confirmed_by="owner",
                        confirmed_at=ts,
                        active=True,
                        score=cand.score,
                    )
                    _record_mapping(mapping)
                    owner_confirmed.append(mapping)
            else:
                remaining_pending.extend(batch)

    return BootstrapResult(
        auto_mapped=tuple(auto_mapped),
        owner_confirmed=tuple(owner_confirmed),
        pending_confirmations=tuple(remaining_pending),
        unmatched_lines=tuple(unmatched),
        batch_question_ids=tuple(batch_qids),
    )


__all__ = [
    "BootstrapCandidate",
    "BootstrapResult",
    "ConfirmedBy",
    "DemandMatchResult",
    "GrocyProduct",
    "InMemorySkuMapStore",
    "MatchScoreBreakdown",
    "MatcherConfig",
    "ProposedGrocyProduct",
    "SkuMapDecision",
    "SkuMapStore",
    "SkuMapping",
    "bootstrap_from_orders",
    "match_demand",
    "parse_brand_policy",
    "parse_product_lock",
    "parse_required_attributes",
    "propose_grocy_product",
    "resolve_brand_policy",
    "resolve_product_lock",
    "score_offer_match",
    "token_set_similarity",
]
