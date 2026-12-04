"""End-to-end quote & gated cart-population pipeline (§8, INV-1..INV-8, NFR-3)."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import re
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Final

from .adapters.base import MerchantAdapter, execute_guarded_add_to_cart
from .cache import DEFAULT_CACHE_TTLS, ResponseCache
from .errors import (
    AuthError,
    CartPolicyRequiredError,
    GroceryHubError,
    PlanApprovalRequiredError,
    Unavailable,
)
from .invariants import (
    assert_adapter_has_no_place_order,
    assert_order_placement_disabled,
    validate_cart_mutation_gate,
)
from .matcher import (
    USO_SEARCH_WORDS,
    ConfirmedBy,
    GrocyProduct,
    MatcherConfig,
    ProposedGrocyProduct,
    SkuMapping,
    SkuMapStore,
    _has_incompatible_attributes,
    match_demand,
    resolve_brand_policy,
    token_set_similarity,
)
from .models import (
    Address,
    Availability,
    CartPolicyChoice,
    CartSnapshot,
    Demand,
    Match,
    MerchantPlan,
    Offer,
    PlanApproval,
    PlanItem,
    PurchasePlan,
    QtySku,
    ShippingQuote,
    compute_basket_hash,
)
from .models import (
    Option as DialogOption,
)
from .money import Money, format_cop, multiply_money, sum_money
from .optimizer import (
    MerchantShippingModel,
    OptimizerConfig,
    build_shipping_model_from_observations,
    compute_max_total,
    optimize_top_k_plans,
    reprice_plan_with_live_shipping,
)
from .units import (
    extract_attributes,
    extract_dimensions,
    format_unit_price,
    normalize_offer,
    normalize_text,
    parse_pack_optional,
    tokenize_product,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Mapping, Sequence

    from .dialog import UserDialogChannel
    from .llm_assistant import LocalLlmAssistant
    from .store import GroceryStore

type ProgressCallback = Callable[[str, Mapping[str, Any]], Awaitable[None] | None]

DEFAULT_SEARCH_TTL_S: Final[float] = DEFAULT_CACHE_TTLS["search"]
DEFAULT_AVAILABILITY_TTL_S: Final[float] = DEFAULT_CACHE_TTLS["availability"]

# Split on newlines, semicolons, or commas NOT acting as decimal separators (e.g. 1,5L).
_LIST_SPLIT_RE: Final[re.Pattern[str]] = re.compile(r"(?<!\d),(?!\d)|[\n;]+")
_BULLET_PREFIX_RE: Final[re.Pattern[str]] = re.compile(r"^\s*(?:[-*•]+|\d+[.)])\s+")
_TRAILING_MULT_RE: Final[re.Pattern[str]] = re.compile(
    r"(?:^|\s)\(?\s*[xX*]\s*(\d+)\s*\)?\s*$"
)
_LEADING_MULT_RE: Final[re.Pattern[str]] = re.compile(
    r"^\s*(?:[xX*]\s*(\d+)|(\d+)\s*[xX*])\s+(.+?)\s*$"
)
_LEADING_COUNT_UNIT_RE: Final[re.Pattern[str]] = re.compile(
    r"^\s*(\d+)\s+(uds?|unds?|unidades?|paquetes?|pqts?|bolsas?|cajas?|botellas?|latas?)\s+(.+?)\s*$",
    re.IGNORECASE,
)
_LEADING_BARE_QTY_RE: Final[re.Pattern[str]] = re.compile(r"^\s*(\d+)\s+(.+?)\s*$")
_UNIT_TOKENS: Final[frozenset[str]] = frozenset(
    {
        "g",
        "gr",
        "grs",
        "gramo",
        "gramos",
        "kg",
        "kilo",
        "kilos",
        "ml",
        "l",
        "lt",
        "lts",
        "litro",
        "litros",
        "cc",
        "cm3",
        "oz",
        "lb",
        "lbs",
        "libra",
        "libras",
    }
)
_CONVERSATIONAL_PREFIXES: Final[tuple[str, ...]] = (
    "hola",
    "buenos dias",
    "buenas tardes",
    "buenas noches",
    "por favor",
    "gracias",
    "necesito que",
    "quiero que",
    "me puedes",
    "puedes",
    "cuanto",
    "cuánto",
    "lo de siempre",
    "como siempre",
    "algo para",
    "algo de",
    "cualquier cosa",
    "agrega al carrito",
    "agregar al carrito",
    "agregalo al carrito",
    "llena el carrito",
    "llenar el carrito",
    "llenar carrito",
    "pon en el carrito",
    "poner en el carrito",
)
_CONVERSATIONAL_EXACT: Final[frozenset[str]] = frozenset(
    {
        "si",
        "no",
        "ok",
        "okay",
        "listo",
        "dale",
        "perfecto",
        "confirmar",
        "aprobar",
        "cancelar",
        "gracias",
    }
)
_MAX_DETERMINISTIC_WORDS: Final[int] = 10


class StaleQuoteError(Unavailable):
    """Raised when a quote's search or availability/shipping data exceeds TTL (§8)."""


@dataclass(frozen=True, slots=True)
class PlannerConfig:
    """Configuration for the end-to-end quote & cart-population pipeline (§8)."""

    max_candidates_per_pair: int = 5
    search_ttl_s: float = DEFAULT_SEARCH_TTL_S
    availability_ttl_s: float = DEFAULT_AVAILABILITY_TTL_S
    cart_policy_timeout_s: int = 600
    plan_approval_timeout_s: int = 1800
    matcher_config: MatcherConfig = field(default_factory=MatcherConfig)
    optimizer_config: OptimizerConfig = field(default_factory=OptimizerConfig)
    default_shipping_models: Mapping[str, MerchantShippingModel] = field(default_factory=dict)
    strict_plan_audit: bool = True

    def __post_init__(self) -> None:
        if self.max_candidates_per_pair <= 0:
            raise ValueError("PlannerConfig.max_candidates_per_pair must be > 0")
        if self.search_ttl_s < 0 or self.availability_ttl_s < 0:
            raise ValueError("PlannerConfig TTLs must be >= 0")
        if self.cart_policy_timeout_s <= 0 or self.plan_approval_timeout_s <= 0:
            raise ValueError("PlannerConfig timeouts must be > 0")


@dataclass(frozen=True, slots=True)
class QuoteResult:
    """Complete output of running the §8 UC-1 quote pipeline."""

    plan: PurchasePlan
    demands: tuple[Demand, ...]
    unparsed_lines: tuple[str, ...]
    cart_policies: Mapping[str, CartPolicyChoice]
    existing_carts: Mapping[str, CartSnapshot]
    candidate_plans: tuple[PurchasePlan, ...]
    proposed_grocy_products: tuple[ProposedGrocyProduct, ...]
    pending_question_ids: tuple[str, ...]
    availabilities: tuple[Availability, ...]
    live_shipping_quotes: tuple[ShippingQuote, ...]
    merchant_errors: Mapping[str, str] = field(default_factory=dict)
    merchant_error_types: Mapping[str, str] = field(default_factory=dict)
    runner_up_by_demand: Mapping[str, Offer] = field(default_factory=dict)


def _parse_confirmed_by(value: str) -> ConfirmedBy:
    """Narrow stored confirmed_by string to ConfirmedBy literal."""
    if value == "auto":
        return "auto"
    if value == "owner":
        return "owner"
    if value == "order_history":
        return "order_history"
    raise ValueError(f"Invalid confirmed_by value in store: {value!r}")


class _StoreSkuMapAdapter(SkuMapStore):
    """Bridges core/matcher.py SkuMapStore protocol onto core/store.py GroceryStore."""

    def __init__(
        self,
        store: GroceryStore,
        known_offers: Mapping[tuple[str, str], Offer] | None = None,
    ) -> None:
        self._store = store
        self._known_offers = known_offers or {}

    def get_active_mapping(
        self,
        grocy_product_id: int,
        merchant_id: str,
    ) -> SkuMapping | None:
        entry = self._store.get_sku_map(grocy_product_id, merchant_id, active_only=True)
        if entry is None:
            return None
        sku_rec = self._store.get_sku(entry.sku_id)
        if sku_rec is None:
            return None
        return SkuMapping(
            grocy_product_id=entry.grocy_product_id,
            merchant_id=entry.merchant_id,
            sku=sku_rec.sku,
            level=entry.level,
            confirmed_by=_parse_confirmed_by(entry.confirmed_by),
            confirmed_at=entry.confirmed_at,
            active=entry.active,
        )

    def list_active_mappings(self, grocy_product_id: int) -> Sequence[SkuMapping]:
        entries = self._store.get_sku_maps_for_product(grocy_product_id, active_only=True)
        mappings: list[SkuMapping] = []
        for entry in entries:
            sku_rec = self._store.get_sku(entry.sku_id)
            if sku_rec is None:
                continue
            mappings.append(
                SkuMapping(
                    grocy_product_id=entry.grocy_product_id,
                    merchant_id=entry.merchant_id,
                    sku=sku_rec.sku,
                    level=entry.level,
                    confirmed_by=_parse_confirmed_by(entry.confirmed_by),
                    confirmed_at=entry.confirmed_at,
                    active=entry.active,
                )
            )
        return mappings

    def save_mapping(self, mapping: SkuMapping) -> None:
        sku_rec = self._store.get_sku_by_merchant_sku(mapping.merchant_id, mapping.sku)
        if sku_rec is None:
            offer = self._known_offers.get((mapping.merchant_id, mapping.sku))
            if offer is not None:
                sku_id = self._store.upsert_sku(
                    offer.merchant_id,
                    offer.sku,
                    offer.name,
                    ean=offer.ean,
                    brand=offer.brand,
                    pack_qty=offer.pack_qty,
                    pack_unit=offer.pack_unit,
                    url=offer.url,
                    seen_at=offer.observed_at,
                )
            else:
                sku_id = self._store.upsert_sku(
                    mapping.merchant_id,
                    mapping.sku,
                    mapping.sku,
                    seen_at=mapping.confirmed_at,
                )
        else:
            sku_id = sku_rec.id

        self._store.upsert_sku_map(
            mapping.grocy_product_id,
            mapping.merchant_id,
            sku_id,
            level=mapping.level,
            confirmed_by=mapping.confirmed_by,
            confirmed_at=mapping.confirmed_at,
            active=mapping.active,
        )


def _to_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _default_now() -> datetime:
    return datetime.now(tz=UTC)


async def _emit_progress(
    on_progress: ProgressCallback | None,
    stage: str,
    payload: Mapping[str, Any],
) -> None:
    if on_progress is None:
        return
    with contextlib.suppress(Exception):
        res = on_progress(stage, payload)
        if res is not None:
            await res


async def _record_recoverable_merchant_error(
    merchant_id: str,
    step: str,
    exc: Exception,
    *,
    merchant_errors: dict[str, str] | None,
    merchant_error_types: dict[str, str] | None,
    on_progress: ProgressCallback | None,
) -> None:
    detail = str(exc) or type(exc).__name__
    err_type = type(exc).__name__
    if merchant_errors is not None:
        merchant_errors[merchant_id] = detail
    if merchant_error_types is not None:
        merchant_error_types[merchant_id] = err_type
    await _emit_progress(
        on_progress,
        "merchant_error",
        {
            "merchant_id": merchant_id,
            "step": step,
            "error_type": err_type,
            "error": detail,
        },
    )


def _looks_unparseable_segment(segment: str) -> bool:
    """Return True if segment looks conversational, ambiguous, or non-item prose."""
    stripped = segment.strip()
    if not stripped:
        return True
    if "?" in stripped or "¿" in stripped:
        return True
    if not any(ch.isalpha() for ch in stripped):
        return True
    lowered = stripped.casefold()
    if normalize_text(stripped) in _CONVERSATIONAL_EXACT:
        return True
    for prefix in _CONVERSATIONAL_PREFIXES:
        if lowered == prefix or lowered.startswith(f"{prefix} "):
            return True
    words = lowered.split()
    return len(words) > _MAX_DETERMINISTIC_WORDS


def _build_linked_demand(demand: Demand, gp: GrocyProduct) -> Demand:
    eff_policy = resolve_brand_policy(gp, demand)
    eff_req = demand.required_attributes or gp.required_attributes
    eff_pack = (
        demand.preferred_pack_size
        if demand.preferred_pack_size is not None
        else (
            gp.size_text
            if parse_pack_optional(demand.raw_text) is None
            else None
        )
    )
    return Demand(
        request_item_id=demand.request_item_id,
        raw_text=demand.raw_text,
        qty=demand.qty,
        grocy_product_id=gp.id,
        unit=demand.unit,
        allow_substitutes=demand.allow_substitutes and gp.allow_substitutes,
        brand_lock=demand.brand_lock or (eff_policy == "brand_locked"),
        brand_policy=eff_policy,
        product_lock=demand.product_lock or gp.product_lock,
        required_attributes=eff_req,
        preferred_pack_size=eff_pack,
    )


def _link_grocy_product(
    demand: Demand,
    grocy_products: Sequence[GrocyProduct],
) -> tuple[Demand, GrocyProduct | None]:
    """Match a Demand to an existing GrocyProduct and propagate policy metadata."""
    if demand.grocy_product_id is not None:
        for gp in grocy_products:
            if gp.id == demand.grocy_product_id:
                return _build_linked_demand(demand, gp), gp
        return demand, None

    if not grocy_products:
        return demand, None

    demand_tokens = tokenize_product(demand.raw_text)
    demand_attrs = extract_attributes(demand.raw_text)
    demand_core = demand_tokens.core_tokens or demand_tokens.tokens
    present_ids = {p.id for p in grocy_products}
    eligible_entries: list[
        tuple[GrocyProduct, tuple[str, ...], tuple[str, ...], frozenset[str]]
    ] = []
    best_gp: GrocyProduct | None = None
    best_rank: tuple[float, int, int, int, int, int] = (-1.0, 0, 0, 0, 0, 0)

    for gp in sorted(grocy_products, key=lambda p: p.id):
        gp_text = " ".join(
            part
            for part in (
                gp.name,
                gp.brand or "",
                gp.variant or "",
                gp.size_text if gp.size_text and not parse_pack_optional(gp.name) else "",
            )
            if part
        )
        gp_tokens = tokenize_product(gp_text)
        gp_attrs = extract_attributes(gp_text)
        # Do not auto-link across conflicting dietary, dimension, usage, or grade attributes
        if (
            ("deslactosada" in demand_attrs) != ("deslactosada" in gp_attrs)
            or ("sin_azucar" in demand_attrs) != ("sin_azucar" in gp_attrs)
            or ("condensada" in demand_attrs) != ("condensada" in gp_attrs)
            or _has_incompatible_attributes(demand_attrs, gp_attrs)
        ):
            continue
        full_score = token_set_similarity(
            demand_tokens.tokens, gp_tokens.tokens, use_rapidfuzz=False
        )
        gp_name_tokens = tokenize_product(gp.name, brand=gp.brand)
        gp_name_core = gp_name_tokens.core_tokens or gp_name_tokens.tokens
        eligible_entries.append((gp, gp_tokens.tokens, gp_name_core, gp_attrs))
        name_score = (
            token_set_similarity(demand_core, gp_name_core, use_rapidfuzz=False)
            if demand_core and gp_name_core
            else 0.0
        )
        score = max(full_score, name_score)
        policy = resolve_brand_policy(gp)
        cand_rank = (
            score,
            len(demand_attrs & gp_attrs),
            1 if gp.is_generic_parent else 0,
            1 if policy == "brand_agnostic" else 0,
            1 if gp.watch_price else 0,
            -gp.id,
        )
        if cand_rank > best_rank:
            best_rank = cand_rank
            best_gp = gp

    if best_gp is not None and best_rank[0] >= 0.85:
        return _build_linked_demand(demand, best_gp), best_gp

    # Unique head-noun containment fallback when Grocy adds descriptor words (e.g. "mantequilla"
    # -> "Mantequilla con Sal Colanta 250 g") and exactly 1 non-child catalog product matches.
    d_core_ordered = [
        _singularize_es(tok)
        for tok in demand_core
        if _singularize_es(tok) not in {"bolsa", "rollo", "paquete"}
    ]
    if d_core_ordered:
        d_head = d_core_ordered[0]
        d_core_set = set(d_core_ordered)
        containment_hits: list[GrocyProduct] = []
        for gp, gp_all_toks, gp_name_core, gp_attrs in eligible_entries:
            if gp.parent_product_id is not None and gp.parent_product_id in present_ids:
                continue
            if demand_attrs and not (demand_attrs <= gp_attrs):
                continue
            gp_name_sing = [
                _singularize_es(tok)
                for tok in gp_name_core
                if _singularize_es(tok) not in {"bolsa", "rollo", "paquete"}
            ]
            if not gp_name_sing or gp_name_sing[0] != d_head:
                continue
            gp_full_sing = {_singularize_es(tok) for tok in gp_all_toks}
            if d_core_set <= (set(gp_name_sing) | gp_full_sing):
                containment_hits.append(gp)
        if len(containment_hits) == 1 and not find_ambiguous_grocy_candidates(
            demand, grocy_products
        ):
            unique_gp = containment_hits[0]
            return _build_linked_demand(demand, unique_gp), unique_gp

    return demand, None


def parse_shopping_list(
    text: str,
    *,
    grocy_products: Sequence[GrocyProduct] = (),
) -> tuple[list[Demand], list[str]]:
    """Parse Spanish/es-CO shopping text into Demands and unparsed lines (§8.1)."""
    if not text or not text.strip():
        return [], []

    demands: list[Demand] = []
    unparsed: list[str] = []
    item_idx = 0

    for raw_part in _LIST_SPLIT_RE.split(text):
        cleaned = _BULLET_PREFIX_RE.sub("", raw_part).strip()
        if not cleaned:
            continue
        if _looks_unparseable_segment(cleaned):
            unparsed.append(cleaned)
            continue

        qty = 1.0
        unit: str | None = None
        item_text = cleaned
        has_leading_qty = False

        # Check leading multiplier: "2x leche", "x3 arroz"
        lead_mult = _LEADING_MULT_RE.match(item_text)
        if lead_mult is not None:
            raw_qty = lead_mult.group(1) or lead_mult.group(2)
            assert raw_qty is not None
            qty_val = int(raw_qty)
            if qty_val > 0:
                qty = float(qty_val)
                item_text = lead_mult.group(3).strip()
                has_leading_qty = True
        else:
            # Check leading count+unit: "2 paquetes arepas", "3 uds huevos"
            lead_cu = _LEADING_COUNT_UNIT_RE.match(item_text)
            if lead_cu is not None:
                qty_val = int(lead_cu.group(1))
                if qty_val > 0:
                    qty = float(qty_val)
                    unit = lead_cu.group(2).lower()
                    item_text = lead_cu.group(3).strip()
                    has_leading_qty = True
            else:
                # Check leading bare integer: "2 leche deslactosada 1L"
                # Do NOT consume "2" in "2 kg arroz" (where next token is a measurement unit).
                lead_bare = _LEADING_BARE_QTY_RE.match(item_text)
                if lead_bare is not None:
                    rest = lead_bare.group(2).strip()
                    first_word = rest.split()[0].casefold().rstrip(".,;")
                    if first_word not in _UNIT_TOKENS:
                        qty_val = int(lead_bare.group(1))
                        if qty_val > 0:
                            qty = float(qty_val)
                            item_text = rest
                            has_leading_qty = True

        # Check trailing multiplier only when no leading quantity was specified
        # (so pack-size product names like "1 Huevos x15" keep qty=1.0).
        if not has_leading_qty:
            trail_mult = _TRAILING_MULT_RE.search(item_text)
            if trail_mult is not None:
                trail_qty = int(trail_mult.group(1))
                candidate_prefix = item_text[: trail_mult.start()].strip()
                has_alpha = any(ch.isalpha() for ch in candidate_prefix)
                if trail_qty > 0 and candidate_prefix and has_alpha:
                    qty = float(trail_qty)
                    item_text = candidate_prefix

        if _looks_unparseable_segment(item_text):
            unparsed.append(cleaned)
            continue

        item_idx += 1
        demand = Demand(
            request_item_id=f"item-{item_idx:03d}",
            raw_text=item_text,
            qty=qty,
            unit=unit,
        )
        linked, _ = _link_grocy_product(demand, grocy_products)
        demands.append(linked)

    return demands, unparsed


_NL_FALLBACK_HINT_RE: Final[re.Pattern[str]] = re.compile(
    r"\b(?:mandame|mándame|traeme|tráeme|trae|comprame|cómprame|compra|"
    r"pideme|pídeme|pide|agrega|agregame|agrégame|necesito|quiero|"
    r"se acabo|se acabó|nos falta|me falta|dormi|dormí|amaneci|amanecí|"
    r"llueve|llegue|llegué)\b",
    re.IGNORECASE,
)


def _needs_llm_message_fallback(
    raw_text: str,
    demands: Sequence[Demand],
    unparsed: Sequence[str],
) -> bool:
    if unparsed:
        return True
    if _NL_FALLBACK_HINT_RE.search(raw_text) is not None:
        return True
    return any(
        d.grocy_product_id is None and len(d.raw_text.split()) >= 5
        for d in demands
    )


async def parse_shopping_list_with_llm(
    text: str,
    *,
    grocy_products: Sequence[GrocyProduct] = (),
    llm_assistant: LocalLlmAssistant | None = None,
) -> tuple[list[Demand], list[str]]:
    """Parse list deterministically first, then fall back to local LLM for conversational text."""
    demands, unparsed = parse_shopping_list(text, grocy_products=grocy_products)
    if llm_assistant is None or not text.strip():
        return demands, unparsed
    if not _needs_llm_message_fallback(text, demands, unparsed):
        return demands, unparsed

    llm_res = await llm_assistant.parse_whatsapp_message(text)
    if llm_res is None:
        return demands, unparsed
    if llm_res.intent in ("small_talk", "cart_command"):
        return [], [text.strip()]
    if llm_res.intent != "shopping_list" or not llm_res.items:
        return demands, unparsed

    llm_demands: list[Demand] = []
    for idx, item in enumerate(llm_res.items, start=1):
        demand_text = " ".join(
            part for part in (item.raw_text, *item.attributes) if part
        ).strip()
        if not demand_text:
            continue
        demand = Demand(
            request_item_id=f"item-{idx:03d}",
            raw_text=demand_text,
            qty=item.qty,
            unit=item.unit,
        )
        linked, _ = _link_grocy_product(demand, grocy_products)
        llm_demands.append(linked)

    if not llm_demands:
        return demands, unparsed
    return llm_demands, []


def _shortlist_grocy_candidates(
    demand: Demand,
    grocy_products: Sequence[GrocyProduct],
    *,
    max_items: int = 12,
) -> list[GrocyProduct]:
    """Select compact candidate Grocy products for LLM catalog disambiguation."""
    ambiguous = find_ambiguous_grocy_candidates(demand, grocy_products, max_candidates=max_items)
    if ambiguous:
        return ambiguous
    if not grocy_products:
        return []
    present_ids = {gp.id for gp in grocy_products}
    scored: list[tuple[float, int, GrocyProduct]] = []
    for gp in grocy_products:
        if gp.parent_product_id is not None and gp.parent_product_id in present_ids:
            continue
        gp_text = f"{gp.name} {gp.category or ''} {gp.variant or ''} {gp.search_query or ''}"
        sim = token_set_similarity(demand.raw_text, gp_text, use_rapidfuzz=False)
        scored.append((sim, -gp.id, gp))
    scored.sort(key=lambda item: (-item[0], -item[1]))
    return [gp for _, _, gp in scored[:max_items]]


def _singularize_es(tok: str) -> str:
    if len(tok) >= 5 and tok.endswith("s") and not tok.endswith(("ss", "us", "is")):
        return tok[:-1]
    return tok


def find_ambiguous_grocy_candidates(
    demand: Demand,
    grocy_products: Sequence[GrocyProduct],
    *,
    max_candidates: int = 6,
) -> list[GrocyProduct]:
    """Return Grocy products when a generic demand matches multiple sizes/types."""
    if demand.grocy_product_id is not None or not grocy_products:
        return []

    demand_attrs = extract_attributes(demand.raw_text)
    if any(a.startswith(("dim:", "uso_", "tam_")) for a in demand_attrs):
        return []

    d_tokens = tokenize_product(demand.raw_text)
    d_all_sing = {_singularize_es(t) for t in d_tokens.tokens}
    d_core_sing = {
        _singularize_es(t)
        for t in (d_tokens.core_tokens or d_tokens.tokens)
        if _singularize_es(t) not in {"bolsa", "rollo", "paquete"}
    }
    if not d_core_sing:
        return []

    present_ids = {gp.id for gp in grocy_products}
    is_trash_bag_query = "basura" in d_all_sing

    candidates: list[GrocyProduct] = []
    for gp in sorted(grocy_products, key=lambda p: (p.name.casefold(), p.id)):
        if gp.parent_product_id is not None and gp.parent_product_id in present_ids:
            continue
        gp_full_text = " ".join(
            part for part in (gp.name, gp.brand or "", gp.variant or "", gp.size_text or "") if part
        )
        gp_attrs = extract_attributes(gp_full_text)
        if _has_incompatible_attributes(demand_attrs, gp_attrs):
            continue
        if demand_attrs and not (demand_attrs <= gp_attrs):
            continue

        gp_tokens = tokenize_product(gp_full_text)
        gp_name_tokens = tokenize_product(gp.name, brand=gp.brand)
        gp_all_sing = {_singularize_es(t) for t in gp_tokens.tokens} | set(gp_tokens.packaging)
        gp_name_sing = {_singularize_es(t) for t in gp_name_tokens.tokens} | set(
            gp_name_tokens.packaging
        )

        if is_trash_bag_query:
            has_bag = "bolsa" in gp_all_sing or "bolsa" in gp_tokens.packaging
            matched = "basura" in gp_all_sing or (
                has_bag and bool(gp_all_sing & {"papelera", "mascota"})
            )
        else:
            matched = d_core_sing <= gp_name_sing
        if matched:
            candidates.append(gp)

    if len(candidates) < 2:
        return []

    # Confirm candidates meaningfully differ in dimension, usage, pack size, or attributes.
    distinct_sigs: set[tuple[tuple[str, ...], tuple[str, ...], str | None, str | None]] = set()
    for gp in candidates:
        gp_text = f"{gp.name} {gp.variant or ''} {gp.size_text or ''}"
        attrs = extract_attributes(gp_text)
        dims = tuple(sorted(a for a in attrs if a.startswith("dim:")))
        other_attrs = tuple(sorted(a for a in attrs if not a.startswith("dim:")))
        pack = parse_pack_optional(gp.size_text or gp.name)
        pack_sig = f"{pack.norm_unit}:{pack.base_amount:g}" if pack is not None else None
        distinct_sigs.add((dims, other_attrs, pack_sig, gp.brand.lower() if gp.brand else None))

    if len(distinct_sigs) < 2:
        return []
    return candidates[:max_candidates]


def _link_chosen_grocy_product(demand: Demand, chosen_gp: GrocyProduct) -> Demand:
    eff_policy = resolve_brand_policy(chosen_gp, demand)
    gp_full = f"{chosen_gp.name} {chosen_gp.size_text or ''}"
    dims = extract_dimensions(gp_full)
    attrs = extract_attributes(gp_full)
    req_list: list[str] = list(chosen_gp.required_attributes)
    for d in sorted(dims):
        dim_short = d.removeprefix("dim:")
        if dim_short not in req_list:
            req_list.append(dim_short)
    for attr in sorted(attrs):
        if attr.startswith("uso_"):
            word = USO_SEARCH_WORDS.get(attr, attr)
            if word not in req_list:
                req_list.append(word)

    search_raw = chosen_gp.search_query or chosen_gp.name
    if chosen_gp.search_query is None and eff_policy == "brand_agnostic" and chosen_gp.brand:
        pattern = rf"\b{re.escape(chosen_gp.brand.strip())}\b"
        stripped = re.sub(pattern, "", search_raw, flags=re.IGNORECASE)
        stripped = re.sub(r"\s+", " ", stripped).strip()
        if stripped:
            search_raw = stripped

    enriched_base = Demand(
        request_item_id=demand.request_item_id,
        raw_text=search_raw,
        qty=demand.qty,
        grocy_product_id=chosen_gp.id,
        unit=demand.unit,
        allow_substitutes=demand.allow_substitutes and chosen_gp.allow_substitutes,
        brand_lock=demand.brand_lock or (eff_policy == "brand_locked"),
        brand_policy=eff_policy,
        required_attributes=tuple(dict.fromkeys(req_list)),
        preferred_pack_size=(
            chosen_gp.size_text if parse_pack_optional(search_raw) is None else None
        ),
    )
    linked, _ = _link_grocy_product(enriched_base, [chosen_gp])
    return linked


async def resolve_cart_policies(
    adapters: Mapping[str, MerchantAdapter],
    dialog: UserDialogChannel,
    *,
    store: GroceryStore | None = None,
    quote_id: str = "quote",
    timeout_s: int = 600,
    preselected_policies: Mapping[str, CartPolicyChoice] | None = None,
    now: datetime | None = None,
    continue_on_merchant_error: bool = False,
    merchant_errors: dict[str, str] | None = None,
    merchant_error_types: dict[str, str] | None = None,
    on_progress: ProgressCallback | None = None,
) -> tuple[dict[str, CartPolicyChoice], dict[str, CartSnapshot]]:
    """Inspect existing carts and resolve INV-2 cart policies before quoting/mutating."""
    ts = _to_utc(now) if now is not None else _default_now()
    resolved_policies: dict[str, CartPolicyChoice] = {}
    existing_carts: dict[str, CartSnapshot] = {}

    for merchant_id in sorted(adapters):
        adapter = adapters[merchant_id]
        try:
            cart = await adapter.read_cart()
        except AuthError:
            # Merchants whose cart endpoint requires login (e.g. Magento 2) cannot be
            # inspected without credentials; default safely to 'leave' (INV-2).
            existing_carts[merchant_id] = CartSnapshot(
                merchant_id=merchant_id,
                captured_at=ts,
                items=(),
                subtotal=0,
            )
            resolved_policies[merchant_id] = CartPolicyChoice(
                merchant_id=merchant_id,
                policy="leave",
                decided_at=ts,
                timed_out=False,
            )
            continue
        except (GroceryHubError, TimeoutError, OSError) as exc:
            if not continue_on_merchant_error:
                raise
            await _record_recoverable_merchant_error(
                merchant_id,
                "cart",
                exc,
                merchant_errors=merchant_errors,
                merchant_error_types=merchant_error_types,
                on_progress=on_progress,
            )
            existing_carts[merchant_id] = CartSnapshot(
                merchant_id=merchant_id,
                captured_at=ts,
                items=(),
                subtotal=0,
            )
            resolved_policies[merchant_id] = CartPolicyChoice(
                merchant_id=merchant_id,
                policy="leave",
                decided_at=ts,
                timed_out=False,
            )
            continue
        existing_carts[merchant_id] = cart

        if cart.is_empty:
            resolved_policies[merchant_id] = CartPolicyChoice(
                merchant_id=merchant_id,
                policy="leave",
                decided_at=ts,
                timed_out=False,
            )
            continue

        preselected = preselected_policies.get(merchant_id) if preselected_policies else None
        if preselected is not None and (
            preselected.policy != "replace" or preselected.confirmed_by_owner
        ):
            resolved_policies[merchant_id] = preselected
            continue

        items_summary = ", ".join(
            f"{item.qty}x {item.name} ({format_cop(item.line_total)})"
            for item in cart.items
        )
        policy_qid = f"cart_policy:{quote_id}:{merchant_id}"
        ans = await dialog.ask_choice(
            policy_qid,
            (
                f"Tu carrito en {merchant_id} ya tiene {len(cart.items)} artículo(s) "
                f"({format_cop(cart.subtotal)}): {items_summary}. "
                "¿Qué hacemos con ese carrito?"
            ),
            [
                DialogOption(
                    id="leave",
                    label="Dejar intacto (leave)",
                    description="No tocar el carrito actual y cotizar aparte",
                ),
                DialogOption(
                    id="include",
                    label="Incluir en el plan (include)",
                    description="Mantener artículos actuales y agregar los nuevos",
                ),
                DialogOption(
                    id="replace",
                    label="Reemplazar carrito (replace)",
                    description="Guardar respaldo, confirmar eliminación y reemplazar",
                ),
            ],
            timeout_s,
            "leave",
        )

        chosen_policy = (
            ans.value
            if (not ans.timed_out and ans.value in {"leave", "include", "replace"})
            else "leave"
        )
        if chosen_policy != "replace":
            resolved_policies[merchant_id] = CartPolicyChoice(
                merchant_id=merchant_id,
                policy=chosen_policy,  # type: ignore[arg-type]
                decided_at=ts,
                timed_out=ans.timed_out,
                snapshot=cart,
            )
            continue

        # INV-2: replace requires snapshot_cart + persistence + explicit second confirmation
        snapshot = await adapter.snapshot_cart()
        if store is not None:
            await store.async_save_cart_snapshot(snapshot)
            await store.async_record_audit(
                "planner",
                "cart_snapshot",
                (
                    f"merchant={merchant_id} snapshot_id={snapshot.snapshot_id} "
                    f"items={len(snapshot.items)}"
                ),
                ts=ts,
            )

        removed_list = ", ".join(
            f"{item.qty}x {item.name} [SKU {item.sku}]"
            for item in snapshot.items
        )
        confirm_qid = f"cart_replace_confirm:{quote_id}:{merchant_id}:{snapshot.snapshot_id}"
        confirm_ans = await dialog.ask_choice(
            confirm_qid,
            (
                f"Confirmar reemplazo en {merchant_id}. Se eliminarán exactamente: "
                f"{removed_list}. Respaldo guardado ({snapshot.snapshot_id}). ¿Confirmas?"
            ),
            [
                DialogOption(
                    id="confirm_replace",
                    label="Sí, reemplazar carrito",
                ),
                DialogOption(
                    id="cancel_leave",
                    label="No, dejar carrito intacto",
                ),
            ],
            timeout_s,
            "cancel_leave",
        )

        if not confirm_ans.timed_out and confirm_ans.value == "confirm_replace":
            resolved_policies[merchant_id] = CartPolicyChoice(
                merchant_id=merchant_id,
                policy="replace",
                decided_at=ts,
                timed_out=False,
                snapshot=snapshot,
                removed_items_confirmed=snapshot.items,
                confirmed_by_owner=True,
            )
        else:
            resolved_policies[merchant_id] = CartPolicyChoice(
                merchant_id=merchant_id,
                policy="leave",
                decided_at=ts,
                timed_out=confirm_ans.timed_out,
                snapshot=snapshot,
                removed_items_confirmed=(),
                confirmed_by_owner=False,
            )

    return resolved_policies, existing_carts


def find_stale_items(
    plan: PurchasePlan,
    *,
    now: datetime | None = None,
    search_ttl_s: float = DEFAULT_SEARCH_TTL_S,
    availability_ttl_s: float = DEFAULT_AVAILABILITY_TTL_S,
    availabilities: Sequence[Availability] = (),
    shipping_quotes: Sequence[ShippingQuote] = (),
) -> list[str]:
    """Return human-readable staleness violations against search/availability TTLs (§8)."""
    ref_now = _to_utc(now) if now is not None else _default_now()
    stale: list[str] = []

    gen_age = (ref_now - _to_utc(plan.generated_at)).total_seconds()
    if gen_age > availability_ttl_s:
        stale.append(
            f"Quote {plan.quote_id!r} availability/shipping age {int(gen_age)}s "
            f"exceeds TTL {int(availability_ttl_s)}s"
        )

    for mp in plan.per_merchant:
        for item in mp.items:
            item_age = (ref_now - _to_utc(item.observed_at)).total_seconds()
            if item_age > search_ttl_s:
                stale.append(
                    f"Item {item.sku!r} at {mp.merchant!r} search age {int(item_age)}s "
                    f"exceeds TTL {int(search_ttl_s)}s"
                )

    for avail in availabilities:
        avail_age = (ref_now - _to_utc(avail.checked_at)).total_seconds()
        if avail_age > availability_ttl_s:
            stale.append(
                f"Availability for ({avail.merchant_id!r}, {avail.sku!r}) age "
                f"{int(avail_age)}s exceeds TTL {int(availability_ttl_s)}s"
            )

    for quote in shipping_quotes:
        quote_age = (ref_now - _to_utc(quote.observed_at)).total_seconds()
        if quote_age > availability_ttl_s:
            stale.append(
                f"ShippingQuote for {quote.merchant_id!r} age {int(quote_age)}s "
                f"exceeds TTL {int(availability_ttl_s)}s"
            )

    return stale


async def refresh_plan_if_stale(
    plan: PurchasePlan,
    adapters: Mapping[str, MerchantAdapter],
    address: Address,
    *,
    store: GroceryStore | None = None,
    now: datetime | None = None,
    config: PlannerConfig | None = None,
    availabilities: Sequence[Availability] = (),
    shipping_quotes: Sequence[ShippingQuote] = (),
) -> tuple[PurchasePlan, bool]:
    """Re-check availability and shipping if plan exceeds TTL; return (plan, refreshed)."""
    cfg = config or PlannerConfig()
    ref_now = _to_utc(now) if now is not None else _default_now()
    stale_reasons = find_stale_items(
        plan,
        now=ref_now,
        search_ttl_s=cfg.search_ttl_s,
        availability_ttl_s=cfg.availability_ttl_s,
        availabilities=availabilities,
        shipping_quotes=shipping_quotes,
    )
    if not stale_reasons:
        return plan, False

    refreshed_quotes: dict[str, ShippingQuote] = {}
    refreshed_merchants: list[MerchantPlan] = []
    warnings: list[str] = list(plan.warnings)

    for mp in sorted(plan.per_merchant, key=lambda m: m.merchant):
        adapter = adapters.get(mp.merchant)
        if adapter is None:
            raise StaleQuoteError(
                f"Cannot refresh stale plan for unknown merchant {mp.merchant!r}",
                merchant_id=mp.merchant,
            )

        qty_by_key: dict[tuple[str, str | None], int] = {}
        for item in mp.items:
            key = (item.sku, item.seller)
            qty_by_key[key] = qty_by_key.get(key, 0) + item.qty
        qty_skus = [
            QtySku(sku=sku, qty=qty, seller=seller)
            for (sku, seller), qty in sorted(qty_by_key.items())
        ]

        fresh_avails = await adapter.check_availability(qty_skus, address)
        avail_by_sku = {a.sku: a for a in fresh_avails}
        for sku, req_qty in [(q.sku, q.qty) for q in qty_skus]:
            avail = avail_by_sku.get(sku)
            if avail is None or not avail.deliverable:
                reason = avail.reason if avail is not None else "missing_availability"
                raise StaleQuoteError(
                    f"SKU {sku!r} at {mp.merchant!r} became undeliverable ({reason}) on re-check",
                    merchant_id=mp.merchant,
                )
            if avail.max_qty is not None and req_qty > avail.max_qty:
                raise StaleQuoteError(
                    (
                        f"SKU {sku!r} at {mp.merchant!r} max_qty={avail.max_qty} "
                        f"< {req_qty} on recheck"
                    ),
                    merchant_id=mp.merchant,
                )

        # Refresh item observed_at timestamps & live prices via search when search TTL expired
        item_ts_map: dict[str, datetime] = {}
        refreshed_offers_by_sku: dict[str, Offer] = {}
        has_stale_search = any(
            (ref_now - _to_utc(it.observed_at)).total_seconds() > cfg.search_ttl_s
            for it in mp.items
        )
        if has_stale_search:
            searched_skus: set[str] = set()
            for it in mp.items:
                if (ref_now - _to_utc(it.observed_at)).total_seconds() <= cfg.search_ttl_s:
                    item_ts_map[it.sku] = it.observed_at
                    continue
                if it.sku in searched_skus:
                    continue
                searched_skus.add(it.sku)
                found = await adapter.search(it.name, limit=cfg.max_candidates_per_pair)
                matched_offer = next((o for o in found if o.sku == it.sku), None)
                if matched_offer is not None:
                    try:
                        normalized_offer = normalize_offer(matched_offer)
                    except ValueError:
                        normalized_offer = matched_offer
                    refreshed_offers_by_sku[it.sku] = normalized_offer
                    item_ts_map[it.sku] = normalized_offer.observed_at
                    if normalized_offer.price != it.unit_price:
                        warnings.append(
                            f"Price changed on refresh for {it.sku!r} at {mp.merchant!r}: "
                            f"{format_cop(it.unit_price)} -> {format_cop(normalized_offer.price)}"
                        )
                else:
                    item_ts_map[it.sku] = ref_now

        updated_items_list: list[PlanItem] = []
        for it in mp.items:
            ro = refreshed_offers_by_sku.get(it.sku)
            if ro is not None:
                new_unit_price = ro.price
                new_unit_norm = ro.unit_price_norm
                new_norm_unit = ro.norm_unit
                new_obs_at = ro.observed_at
            else:
                new_unit_price = it.unit_price
                new_unit_norm = it.unit_price_norm
                new_norm_unit = it.norm_unit
                new_obs_at = item_ts_map.get(it.sku, it.observed_at)

            updated_items_list.append(
                PlanItem(
                    demand_id=it.demand_id,
                    grocy_product_id=it.grocy_product_id,
                    sku=it.sku,
                    name=it.name,
                    qty=it.qty,
                    unit_price=new_unit_price,
                    unit_price_norm=new_unit_norm,
                    norm_unit=new_norm_unit,
                    line_total=multiply_money(new_unit_price, it.qty),
                    match_level=it.match_level,
                    substitution=it.substitution,
                    observed_at=new_obs_at,
                    seller=it.seller,
                )
            )
        updated_items = tuple(updated_items_list)
        new_subtotal = sum_money(item.line_total for item in updated_items)
        refreshed_merchants.append(
            MerchantPlan(
                merchant=mp.merchant,
                subtotal=new_subtotal,
                shipping_fee=mp.shipping_fee,
                eta=mp.eta,
                free_shipping_gap=mp.free_shipping_gap,
                items=updated_items,
            )
        )

        quote = await adapter.estimate_shipping(qty_skus, address)
        refreshed_quotes[mp.merchant] = quote
        if store is not None:
            await store.async_record_shipping_obs(quote)

    new_total = sum_money(m.subtotal + m.shipping_fee for m in refreshed_merchants)
    updated_plan = PurchasePlan(
        quote_id=plan.quote_id,
        generated_at=ref_now,
        total=new_total,
        basket_hash=compute_basket_hash(refreshed_merchants, currency=plan.currency),
        max_total=compute_max_total(
            new_total, tolerance_bps=cfg.optimizer_config.max_total_tolerance_bps
        ),
        per_merchant=tuple(refreshed_merchants),
        unfulfilled=plan.unfulfilled,
        alternatives=plan.alternatives,
        warnings=tuple(dict.fromkeys(warnings)),
        currency=plan.currency,
    )
    repriced = reprice_plan_with_live_shipping(
        updated_plan,
        refreshed_quotes,
        config=cfg.optimizer_config,
    )
    if store is not None:
        await store.async_save_quote(
            repriced.quote_id, {"refreshed": True}, repriced, status="refreshed"
        )
    return repriced, True


async def request_plan_approval(
    plan: PurchasePlan,
    dialog: UserDialogChannel,
    *,
    timeout_s: int = 1800,
    now: datetime | None = None,
    config: PlannerConfig | None = None,
    availabilities: Sequence[Availability] = (),
    shipping_quotes: Sequence[ShippingQuote] = (),
    check_staleness: bool = True,
    runner_ups: Mapping[str, Offer] | None = None,
) -> PlanApproval:
    """Ask owner for explicit PlanApproval bound to basket_hash & max_total (INV-2 / AC-10)."""
    cfg = config or PlannerConfig()
    ref_now = _to_utc(now) if now is not None else _default_now()

    if check_staleness:
        stale = find_stale_items(
            plan,
            now=ref_now,
            search_ttl_s=cfg.search_ttl_s,
            availability_ttl_s=cfg.availability_ttl_s,
            availabilities=availabilities,
            shipping_quotes=shipping_quotes,
        )
        if stale:
            raise StaleQuoteError(
                "Plan cannot be presented for approval before refreshing stale observations: "
                + "; ".join(stale)
            )

    merchant_lines: list[str] = []
    for mp in plan.per_merchant:
        header = (
            f"{mp.merchant}: {len(mp.items)} art. ({format_cop(mp.subtotal)} + "
            f"envío {format_cop(mp.shipping_fee)})"
        )
        item_lines: list[str] = []
        for item in mp.items[:8]:
            unit_str = format_unit_price(item.unit_price_norm, item.norm_unit)
            price_part = (
                f"{format_cop(item.line_total)} · {unit_str}"
                if unit_str
                else format_cop(item.line_total)
            )
            item_lines.append(f"  • {item.qty}x {item.name} ({price_part})")
            if runner_ups is not None and item.demand_id in runner_ups:
                alt = runner_ups[item.demand_id]
                alt_unit = format_unit_price(alt.unit_price_norm, alt.norm_unit)
                alt_price = (
                    f"{format_cop(alt.price)} · {alt_unit}"
                    if alt_unit
                    else format_cop(alt.price)
                )
                item_lines.append(f"    ↳ alt: {alt.name} ({alt_price} en {alt.merchant_id})")
        if len(mp.items) > 8:
            item_lines.append(f"  • ... (+{len(mp.items) - 8} más)")
        merchant_lines.append("\n".join([header, *item_lines]))
    unfulfilled_note = (
        f"\nNo disponibles: {len(plan.unfulfilled)}" if plan.unfulfilled else ""
    )
    audit_warnings = [w for w in plan.warnings if w.startswith("🤖")]
    warnings_note = (
        "\n" + "\n".join(audit_warnings[:4])
        if audit_warnings
        else ""
    )
    summary = (
        f"Plan {plan.quote_id} | Total {format_cop(plan.total)} "
        f"(máx {format_cop(plan.max_total)}) | Hash {plan.basket_hash[:12]}\n"
        + "\n".join(merchant_lines)
        + unfulfilled_note
        + warnings_note
    )

    question_id = f"plan_approval:{plan.quote_id}:{plan.basket_hash[:12]}"
    ans = await dialog.ask_choice(
        question_id,
        f"¿Aprobar este plan de compra para llenar carritos?\n{summary}",
        [
            DialogOption(id="approve", label="Aprobar plan"),
            DialogOption(id="reject", label="Rechazar / Cancelar"),
        ],
        timeout_s,
        "reject",
    )

    is_approved = (not ans.timed_out) and (ans.value == "approve")
    return PlanApproval(
        quote_id=plan.quote_id,
        basket_hash=plan.basket_hash,
        max_total=plan.max_total,
        approved_at=ref_now,
        approved=is_approved,
        approver="owner",
    )


def _aggregate_qty_skus(items: Sequence[QtySku]) -> list[QtySku]:
    """Aggregate QtySkus by (sku, seller) so simulation/cart gates receive unique keys."""
    totals: dict[tuple[str, str | None], int] = {}
    for item in items:
        key = (item.sku, item.seller)
        totals[key] = totals.get(key, 0) + item.qty
    return [
        QtySku(sku=sku, qty=qty, seller=seller)
        for (sku, seller), qty in sorted(totals.items(), key=lambda kv: (kv[0][0], kv[0][1] or ""))
    ]


def _aggregate_merchant_qty_skus(merchant_plan: MerchantPlan) -> list[QtySku]:
    """Aggregate PlanItems by (sku, seller) so INV-2 gate receives unique QtySkus."""
    return _aggregate_qty_skus(
        [QtySku(sku=item.sku, qty=item.qty, seller=item.seller) for item in merchant_plan.items]
    )


def _normalize_include_shipping_quote(
    raw_quote: ShippingQuote,
    *,
    existing_subtotal: Money,
    used_combined: bool,
) -> ShippingQuote:
    """Normalize a live ShippingQuote against existing_subtotal for INV-2 'include' policy."""
    if existing_subtotal <= 0:
        return raw_quote

    norm_min_order = (
        max(0, raw_quote.min_order - existing_subtotal)
        if raw_quote.min_order is not None
        else None
    )
    norm_free_over = (
        max(0, raw_quote.free_over - existing_subtotal)
        if raw_quote.free_over is not None
        else None
    )
    if used_combined:
        norm_subtotal = max(0, raw_quote.subtotal - existing_subtotal)
        norm_fee = raw_quote.fee
    else:
        norm_subtotal = raw_quote.subtotal
        combined_subtotal = existing_subtotal + raw_quote.subtotal
        norm_fee = (
            0
            if raw_quote.free_over is not None and combined_subtotal >= raw_quote.free_over
            else raw_quote.fee
        )

    return ShippingQuote(
        merchant_id=raw_quote.merchant_id,
        subtotal=norm_subtotal,
        fee=norm_fee,
        eta_text=raw_quote.eta_text,
        eta_min_hours=raw_quote.eta_min_hours,
        eta_max_hours=raw_quote.eta_max_hours,
        window=raw_quote.window,
        min_order=norm_min_order,
        free_over=norm_free_over,
        observed_at=raw_quote.observed_at,
    )


async def _guarded_adapter_add(
    adapter: MerchantAdapter,
    *,
    items: Sequence[QtySku],
    plan: PurchasePlan,
    policy_choice: CartPolicyChoice | None,
    plan_approval: PlanApproval | None,
) -> CartSnapshot:
    """Invoke INV-2 guarded add_to_cart cleanly for both real and MockMerchantAdapters."""
    # Check policy/approval first via execute_guarded_add_to_cart unless adapter provides
    # add_to_cart_with_approval (MockMerchantAdapter's wrapper calls execute_guarded_add_to_cart).
    add_with_approval = getattr(adapter, "add_to_cart_with_approval", None)
    if callable(add_with_approval):
        result = await add_with_approval(
            list(items),
            plan=plan,
            policy_choice=policy_choice,
            plan_approval=plan_approval,
        )
        assert isinstance(result, CartSnapshot)
        return result

    return await execute_guarded_add_to_cart(
        adapter,
        items=items,
        plan=plan,
        policy_choice=policy_choice,
        plan_approval=plan_approval,
    )


async def populate_carts(
    plan: PurchasePlan,
    policies: Mapping[str, CartPolicyChoice],
    approval: PlanApproval | None,
    adapters: Mapping[str, MerchantAdapter],
    *,
    store: GroceryStore | None = None,
    now: datetime | None = None,
    config: PlannerConfig | None = None,
    check_staleness: bool = True,
    availabilities: Sequence[Availability] = (),
    shipping_quotes: Sequence[ShippingQuote] = (),
    skip_leave_non_empty: bool = True,
) -> dict[str, CartSnapshot]:
    """Populate merchant carts only after INV-2 dual approval and staleness checks (AC-9/AC-10)."""
    assert_order_placement_disabled()
    cfg = config or PlannerConfig()
    ref_now = _to_utc(now) if now is not None else _default_now()

    if check_staleness:
        stale = find_stale_items(
            plan,
            now=ref_now,
            search_ttl_s=cfg.search_ttl_s,
            availability_ttl_s=cfg.availability_ttl_s,
            availabilities=availabilities,
            shipping_quotes=shipping_quotes,
        )
        if stale:
            raise StaleQuoteError(
                "Refusing to populate carts from stale plan: " + "; ".join(stale)
            )

    if approval is None or not approval.approved:
        raise PlanApprovalRequiredError(
            "INV-2 violation: explicit PlanApproval is required before populating carts"
        )

    results: dict[str, CartSnapshot] = {}
    skipped_any = False

    for mp in sorted(plan.per_merchant, key=lambda m: m.merchant):
        adapter = adapters.get(mp.merchant)
        if adapter is None:
            raise Unavailable(
                f"No adapter configured for merchant {mp.merchant!r}",
                merchant_id=mp.merchant,
            )
        assert_adapter_has_no_place_order(adapter)

        policy_choice = policies.get(mp.merchant)
        if policy_choice is None:
            raise CartPolicyRequiredError(
                f"INV-2 violation: missing CartPolicyChoice for {mp.merchant!r}",
                merchant_id=mp.merchant,
            )

        current_cart = await adapter.read_cart()
        qty_skus = _aggregate_merchant_qty_skus(mp)

        if (
            policy_choice.policy == "leave"
            and not current_cart.is_empty
            and skip_leave_non_empty
        ):
            # Validate approval hash/max_total/items even when leaving cart untouched
            if approval.quote_id != plan.quote_id or approval.basket_hash != plan.basket_hash:
                raise PlanApprovalRequiredError(
                    "INV-2 violation: PlanApproval mismatch",
                    merchant_id=mp.merchant,
                )
            if plan.total > approval.max_total:
                raise PlanApprovalRequiredError(
                    "INV-2 / INV-7 violation: plan total exceeds max_total",
                    merchant_id=mp.merchant,
                )
            results[mp.merchant] = current_cart
            skipped_any = True
            if store is not None:
                await store.async_record_audit(
                    "planner",
                    "cart_populate_skipped_leave",
                    f"merchant={mp.merchant} quote_id={plan.quote_id}",
                    ts=ref_now,
                )
            continue

        # Enforce full INV-2 dual-approval gate and execute add_to_cart (handling replace snapshot)
        validate_cart_mutation_gate(
            merchant_id=mp.merchant,
            items_to_add=qty_skus,
            plan=plan,
            policy_choice=policy_choice,
            plan_approval=approval,
            current_cart=current_cart,
        )

        if (
            policy_choice.policy == "replace"
            and policy_choice.snapshot is not None
            and store is not None
        ):
            existing_snaps = await store.async_get_latest_cart_snapshot(mp.merchant)
            if (
                existing_snaps is None
                or existing_snaps.snapshot_id != policy_choice.snapshot.snapshot_id
            ):
                await store.async_save_cart_snapshot(policy_choice.snapshot)
        elif store is not None:
            snapshot_fn = getattr(adapter, "snapshot_cart", None)
            pre_snap = (
                await snapshot_fn()
                if callable(snapshot_fn)
                else current_cart
            )
            if isinstance(pre_snap, CartSnapshot):
                await store.async_save_cart_snapshot(pre_snap)

        updated_cart = await _guarded_adapter_add(
            adapter,
            items=qty_skus,
            plan=plan,
            policy_choice=policy_choice,
            plan_approval=approval,
        )
        readback_cart = await adapter.read_cart()
        final_cart = (
            readback_cart
            if readback_cart.items or not updated_cart.items
            else updated_cart
        )
        results[mp.merchant] = final_cart

        if store is not None:
            actual_qty_by_sku: dict[str, int] = {}
            undeliverable_skus: list[str] = []
            for item in final_cart.items:
                actual_qty_by_sku[item.sku] = actual_qty_by_sku.get(item.sku, 0) + item.qty
                if item.deliverable is False:
                    undeliverable_skus.append(item.sku)
            missing_or_short = [
                f"{req.sku}:{actual_qty_by_sku.get(req.sku, 0)}/{req.qty}"
                for req in qty_skus
                if actual_qty_by_sku.get(req.sku, 0) < req.qty
            ]
            if missing_or_short or undeliverable_skus:
                await store.async_record_audit(
                    "planner",
                    "cart_readback_discrepancy",
                    (
                        f"merchant={mp.merchant} quote_id={plan.quote_id} "
                        f"short={missing_or_short} undeliverable={undeliverable_skus}"
                    ),
                    ts=ref_now,
                )
            await store.async_record_audit(
                "planner",
                "cart_populated",
                (
                    f"merchant={mp.merchant} quote_id={plan.quote_id} "
                    f"policy={policy_choice.policy} items={len(qty_skus)}"
                ),
                ts=ref_now,
            )

    if store is not None:
        status = "partially_populated" if skipped_any else "populated"
        # Update status only if quote exists in store
        if await store.async_get_quote(plan.quote_id) is not None:
            await asyncio.to_thread(store.update_quote_status, plan.quote_id, status)

    return results


async def restore_cart_from_snapshot(
    merchant_id: str,
    snapshot_id: str | None,
    adapter: MerchantAdapter,
    store: GroceryStore,
    *,
    now: datetime | None = None,
) -> CartSnapshot:
    """One-tap restore of a saved CartSnapshot for merchant_id (INV-2 / AC-9)."""
    ref_now = _to_utc(now) if now is not None else _default_now()
    snapshots = await asyncio.to_thread(store.list_cart_snapshots, merchant_id, limit=100)
    target: CartSnapshot | None = None
    if snapshot_id:
        target = next((snap for snap in snapshots if snap.snapshot_id == snapshot_id), None)
    elif snapshots:
        target = snapshots[0]

    if target is None:
        raise Unavailable(
            f"No saved CartSnapshot {snapshot_id!r} found for merchant {merchant_id!r}",
            merchant_id=merchant_id,
        )

    await adapter.restore_cart(target)
    await store.async_record_audit(
        "planner",
        "cart_restored",
        f"merchant={merchant_id} snapshot_id={target.snapshot_id}",
        ts=ref_now,
    )
    return await adapter.read_cart()


class QuotePlanner:
    """Orchestrates UC-1 quote generation, top-K re-simulation, approval, and cart population."""

    def __init__(
        self,
        *,
        adapters: Mapping[str, MerchantAdapter],
        store: GroceryStore,
        cache: ResponseCache,
        dialog: UserDialogChannel,
        config: PlannerConfig | None = None,
        clock: Callable[[], datetime] | None = None,
        llm_assistant: LocalLlmAssistant | None = None,
    ) -> None:
        self.adapters = dict(adapters)
        self.store = store
        self.cache = cache
        self.dialog = dialog
        self.config = config or PlannerConfig()
        self._clock = clock or _default_now
        self.llm_assistant: LocalLlmAssistant | None = llm_assistant

    async def _search_merchant_candidates(
        self,
        merchant_id: str,
        adapter: MerchantAdapter,
        demand: Demand,
        *,
        ean: str | None,
        address_hash: str,
        search_text: str | None = None,
    ) -> list[Offer]:
        """Fetch normalized Offers for (merchant, demand) using ResponseCache -> adapter.search."""
        effective_query = (search_text if search_text is not None else demand.raw_text).strip()
        query_key = f"{effective_query.lower()}|ean={ean or ''}"
        cached = await self.cache.aget(
            merchant_id,
            "search",
            query_key,
            address_hash=address_hash,
        )
        if isinstance(cached, list):
            offers = [Offer.from_dict(item) for item in cached]
            return offers[: self.config.max_candidates_per_pair]

        raw_offers = await adapter.search(
            effective_query,
            ean=ean,
            limit=self.config.max_candidates_per_pair,
        )
        normalized: list[Offer] = []
        for offer in raw_offers[: self.config.max_candidates_per_pair]:
            try:
                normalized.append(normalize_offer(offer))
            except ValueError:
                normalized.append(offer)

        await self.cache.aset(
            merchant_id,
            "search",
            query_key,
            [o.to_dict() for o in normalized],
            address_hash=address_hash,
            ttl_seconds=self.config.search_ttl_s,
        )
        return normalized

    async def _check_merchant_availability_batched(
        self,
        merchant_id: str,
        adapter: MerchantAdapter,
        qty_skus: list[QtySku],
        address: Address,
    ) -> list[Availability]:
        """Check availability in ONE batched stateless call per merchant (with cache)."""
        if not qty_skus:
            return []

        addr_hash = address.address_hash()
        results_by_sku: dict[str, Availability] = {}
        uncached: list[QtySku] = []

        for req in qty_skus:
            cached_raw = await self.cache.aget(
                merchant_id,
                "availability",
                f"sku={req.sku}|qty={req.qty}|seller={req.seller or ''}",
                address_hash=addr_hash,
            )
            if isinstance(cached_raw, dict):
                avail = Availability.from_dict(cached_raw)
                results_by_sku[req.sku] = avail
            else:
                uncached.append(req)

        if uncached:
            fetched = await adapter.check_availability(uncached, address)
            for avail in fetched:
                results_by_sku[avail.sku] = avail
                matching_req = next((q for q in uncached if q.sku == avail.sku), None)
                qty_tag = matching_req.qty if matching_req is not None else 1
                seller_tag = matching_req.seller if matching_req is not None else ""
                await self.cache.aset(
                    merchant_id,
                    "availability",
                    f"sku={avail.sku}|qty={qty_tag}|seller={seller_tag or ''}",
                    avail.to_dict(),
                    address_hash=addr_hash,
                    ttl_seconds=self.config.availability_ttl_s,
                )

        return [results_by_sku[q.sku] for q in qty_skus if q.sku in results_by_sku]

    async def _build_shipping_models(
        self,
        matches_by_merchant: Mapping[str, list[Match]],
        qty_by_demand: Mapping[str, int],
        address: Address,
        cart_policies: Mapping[str, CartPolicyChoice],
        existing_carts: Mapping[str, CartSnapshot],
        *,
        continue_on_merchant_error: bool = False,
        merchant_errors: dict[str, str] | None = None,
        merchant_error_types: dict[str, str] | None = None,
        failed_merchants: set[str] | None = None,
        on_progress: ProgressCallback | None = None,
    ) -> dict[str, MerchantShippingModel]:
        """Build shipping models from stored history, cold-start probe, or defaults."""
        models: dict[str, MerchantShippingModel] = {}

        for merchant_id in sorted(self.adapters):
            history = await self.store.async_get_shipping_history(merchant_id, limit=50)
            if history:
                base_model = build_shipping_model_from_observations(history)
            elif merchant_id in self.config.default_shipping_models:
                base_model = self.config.default_shipping_models[merchant_id]
            elif failed_merchants is not None and merchant_id in failed_merchants:
                base_model = MerchantShippingModel(merchant_id=merchant_id)
            else:
                # Cold start: probe shipping once using unique candidate SKUs
                m_matches = matches_by_merchant.get(merchant_id, [])
                if m_matches:
                    probe_skus = [
                        QtySku(
                            sku=m.offer.sku,
                            qty=qty_by_demand.get(m.demand_id, 1),
                            seller=m.offer.seller,
                        )
                        for m in m_matches[:3]
                    ]
                    # Deduplicate probe SKUs by (sku, seller)
                    dedup_probe: dict[tuple[str, str | None], QtySku] = {}
                    for q in probe_skus:
                        key = (q.sku, q.seller)
                        if key not in dedup_probe:
                            dedup_probe[key] = q
                    try:
                        quote = await self.adapters[merchant_id].estimate_shipping(
                            list(dedup_probe.values()),
                            address,
                        )
                    except (GroceryHubError, TimeoutError, OSError) as exc:
                        if not continue_on_merchant_error:
                            raise
                        await _record_recoverable_merchant_error(
                            merchant_id,
                            "shipping",
                            exc,
                            merchant_errors=merchant_errors,
                            merchant_error_types=merchant_error_types,
                            on_progress=on_progress,
                        )
                        base_model = MerchantShippingModel(merchant_id=merchant_id)
                    else:
                        await self.store.async_record_shipping_obs(quote)
                        base_model = build_shipping_model_from_observations([quote])
                else:
                    base_model = MerchantShippingModel(merchant_id=merchant_id)

            # Adjust thresholds if existing cart items are included under INV-2 "include"
            policy = cart_policies.get(merchant_id)
            existing = existing_carts.get(merchant_id)
            if (
                policy is not None
                and policy.policy == "include"
                and existing is not None
                and existing.subtotal > 0
            ):
                adjusted_min = (
                    max(0, base_model.min_order - existing.subtotal)
                    if base_model.min_order is not None
                    else None
                )
                adjusted_free = (
                    max(0, base_model.free_over - existing.subtotal)
                    if base_model.free_over is not None
                    else None
                )
                adjusted_tiers = tuple(
                    (max(0, min_sub - existing.subtotal), fee)
                    for min_sub, fee in base_model.tiers
                )
                models[merchant_id] = MerchantShippingModel(
                    merchant_id=merchant_id,
                    tiers=adjusted_tiers,
                    default_fee=base_model.default_fee,
                    free_over=adjusted_free,
                    min_order=adjusted_min,
                    eta_text=base_model.eta_text,
                )
            else:
                models[merchant_id] = base_model

        return models

    async def quote_list(
        self,
        request_text_or_demands: str | Sequence[Demand],
        *,
        address: Address,
        grocy_products: Sequence[GrocyProduct] = (),
        preselected_policies: Mapping[str, CartPolicyChoice] | None = None,
        quote_id: str | None = None,
        on_progress: ProgressCallback | None = None,
        continue_on_merchant_error: bool = False,
    ) -> QuoteResult:
        """Run the full §8 UC-1 quote pipeline and persist the winning PurchasePlan."""
        assert_order_placement_disabled()
        for adapter in self.adapters.values():
            assert_adapter_has_no_place_order(adapter)

        await self.store.async_initialize()
        now_ts = _to_utc(self._clock())
        merchant_errors: dict[str, str] = {}
        merchant_error_types: dict[str, str] = {}
        failed_merchants: set[str] = set()

        if isinstance(request_text_or_demands, str):
            raw_demands, unparsed_lines = await parse_shopping_list_with_llm(
                request_text_or_demands,
                grocy_products=grocy_products,
                llm_assistant=self.llm_assistant,
            )
            request_payload: Any = {
                "raw_text": request_text_or_demands,
                "address_hash": address.address_hash(),
            }
        else:
            raw_demands = []
            for d in request_text_or_demands:
                linked, _ = _link_grocy_product(d, grocy_products)
                raw_demands.append(linked)
            unparsed_lines = []
            request_payload = {
                "demands": [d.to_dict() for d in raw_demands],
                "address_hash": address.address_hash(),
            }

        if quote_id is None:
            digest = hashlib.sha256(
                json.dumps(request_payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
            ).hexdigest()
            resolved_quote_id = f"quote-{digest[:12]}"
        else:
            resolved_quote_id = quote_id

        # Step 2: INV-2 cart policy check before quoting/mutating
        cart_policies, existing_carts = await resolve_cart_policies(
            self.adapters,
            self.dialog,
            store=self.store,
            quote_id=resolved_quote_id,
            timeout_s=self.config.cart_policy_timeout_s,
            preselected_policies=preselected_policies,
            now=now_ts,
            continue_on_merchant_error=continue_on_merchant_error,
            merchant_errors=merchant_errors,
            merchant_error_types=merchant_error_types,
            on_progress=on_progress,
        )

        # Step 3: Candidate retrieval + normalization + deterministic matching
        addr_hash = address.address_hash()
        grocy_by_id = {gp.id: gp for gp in grocy_products}
        known_offers_by_key: dict[tuple[str, str], Offer] = {}
        all_matches: list[Match] = []
        proposed_grocy: list[ProposedGrocyProduct] = []
        pending_qids: list[str] = []

        # Disambiguate generic/unlinked demands against Grocy catalog (LLM + owner prompt)
        disambiguated_demands: list[Demand] = []
        for demand in raw_demands:
            ambiguous = find_ambiguous_grocy_candidates(demand, grocy_products)
            prompt_candidates = list(ambiguous)
            prompt_question = (
                f"'{demand.raw_text}' coincide con varios tamaños/tipos en tu catálogo. "
                "¿Cuál necesitas?"
            )
            if self.llm_assistant is not None and demand.grocy_product_id is None:
                shortlist = _shortlist_grocy_candidates(demand, grocy_products)
                if shortlist:
                    llm_link = await self.llm_assistant.disambiguate_grocy_product(
                        demand.raw_text,
                        shortlist,
                    )
                    if llm_link is not None:
                        if (
                            llm_link.action == "select"
                            and llm_link.grocy_product_id is not None
                        ):
                            chosen_llm = next(
                                (gp for gp in shortlist if gp.id == llm_link.grocy_product_id),
                                None,
                            )
                            if chosen_llm is not None:
                                disambiguated_demands.append(
                                    _link_chosen_grocy_product(demand, chosen_llm)
                                )
                                continue
                        elif llm_link.action == "none":
                            disambiguated_demands.append(demand)
                            continue
                        elif llm_link.action == "ask_owner":
                            prompt_candidates = prompt_candidates or shortlist[:6]
                            if llm_link.suggested_question:
                                prompt_question = llm_link.suggested_question

            if len(prompt_candidates) < 2:
                disambiguated_demands.append(demand)
                continue
            disambig_qid = f"grocy_disambig:{resolved_quote_id}:{demand.request_item_id}"
            options = [
                DialogOption(id=str(gp.id), label=gp.name)
                for gp in prompt_candidates
            ]
            options.append(DialogOption(id="__other__", label="Otra / buscar sin filtrar"))
            ans = await self.dialog.ask_choice(
                disambig_qid,
                prompt_question,
                options,
                self.config.matcher_config.ask_timeout_s,
                None,
            )
            if ans.timed_out or ans.value is None:
                pending_qids.append(disambig_qid)
                disambiguated_demands.append(demand)
                continue
            if ans.value == "__other__":
                disambiguated_demands.append(demand)
                continue
            chosen_gp = next((gp for gp in prompt_candidates if str(gp.id) == ans.value), None)
            if chosen_gp is not None:
                disambiguated_demands.append(_link_chosen_grocy_product(demand, chosen_gp))
            else:
                disambiguated_demands.append(demand)
        raw_demands = disambiguated_demands

        # Collect candidate offers first (merchant-outer) so progress notifications are concise
        offers_per_demand: dict[str, list[Offer]] = {
            d.request_item_id: [] for d in raw_demands
        }
        sorted_merchants = sorted(self.adapters)
        for idx, merchant_id in enumerate(sorted_merchants, start=1):
            adapter = self.adapters[merchant_id]
            await _emit_progress(
                on_progress,
                "searching_merchant",
                {
                    "merchant_id": merchant_id,
                    "item_count": len(raw_demands),
                    "index": idx,
                    "total": len(sorted_merchants),
                },
            )
            merchant_offers_count = 0
            try:
                for demand in raw_demands:
                    gp = (
                        grocy_by_id.get(demand.grocy_product_id)
                        if demand.grocy_product_id
                        else None
                    )
                    eff_policy = resolve_brand_policy(gp, demand)
                    fallback_ean = gp.barcodes[0] if gp is not None and gp.barcodes else None
                    # Brand-agnostic demands must search all competing brands first rather than
                    # filtering to one historical barcode/EAN.
                    ean = None if eff_policy == "brand_agnostic" else fallback_ean
                    search_query = (
                        gp.search_query
                        if gp is not None and gp.search_query
                        else demand.raw_text
                    ).strip()
                    if (
                        gp is not None
                        and not gp.search_query
                        and eff_policy == "brand_locked"
                        and gp.brand
                        and normalize_text(gp.brand) not in normalize_text(search_query)
                    ):
                        search_query = f"{search_query} {gp.brand.strip()}"
                    if demand.required_attributes:
                        norm_q = normalize_text(search_query)
                        missing_attrs = [
                            attr
                            for attr in demand.required_attributes
                            if normalize_text(attr) not in norm_q
                        ]
                        if missing_attrs:
                            search_query = f"{search_query} {' '.join(missing_attrs)}"
                    found = await self._search_merchant_candidates(
                        merchant_id,
                        adapter,
                        demand,
                        ean=ean,
                        address_hash=addr_hash,
                        search_text=search_query,
                    )
                    if not found and eff_policy == "brand_agnostic" and fallback_ean is not None:
                        found = await self._search_merchant_candidates(
                            merchant_id,
                            adapter,
                            demand,
                            ean=fallback_ean,
                            address_hash=addr_hash,
                            search_text=search_query,
                        )
                    merchant_offers_count += len(found)
                    for offer in found:
                        known_offers_by_key[(offer.merchant_id, offer.sku)] = offer
                        offers_per_demand[demand.request_item_id].append(offer)
                        await self.store.async_record_offer(offer, source="search")
            except (GroceryHubError, TimeoutError, OSError) as exc:
                if not continue_on_merchant_error:
                    raise
                failed_merchants.add(merchant_id)
                await _record_recoverable_merchant_error(
                    merchant_id,
                    "search",
                    exc,
                    merchant_errors=merchant_errors,
                    merchant_error_types=merchant_error_types,
                    on_progress=on_progress,
                )
            else:
                await _emit_progress(
                    on_progress,
                    "merchant_searched",
                    {
                        "merchant_id": merchant_id,
                        "offers_found": merchant_offers_count,
                    },
                )

        sku_map_adapter = _StoreSkuMapAdapter(self.store, known_offers=known_offers_by_key)

        expected_brands: dict[str, str] = {}
        for demand in raw_demands:
            gp = grocy_by_id.get(demand.grocy_product_id) if demand.grocy_product_id else None
            if gp is not None and gp.brand and resolve_brand_policy(gp, demand) != "brand_agnostic":
                expected_brands[demand.request_item_id] = gp.brand

            match_res = await match_demand(
                demand,
                offers_per_demand[demand.request_item_id],
                grocy_product=gp,
                sku_map_store=sku_map_adapter,
                dialog=self.dialog,
                config=self.config.matcher_config,
                now=now_ts,
                llm_assistant=self.llm_assistant,
            )
            all_matches.extend(match_res.matches)
            if match_res.proposed_grocy_product is not None:
                proposed_grocy.append(match_res.proposed_grocy_product)
            pending_qids.extend(match_res.pending_question_ids)

        # Step 4: Batched stateless availability check (1 call per merchant, NEVER mutates cart)
        qty_by_demand = {
            d.request_item_id: max(1, int(d.qty) if float(d.qty).is_integer() else int(d.qty) + 1)
            for d in raw_demands
        }
        matches_by_merchant: dict[str, list[Match]] = {}
        for match in all_matches:
            matches_by_merchant.setdefault(match.offer.merchant_id, []).append(match)

        active_matched_merchants = [
            m
            for m in sorted_merchants
            if matches_by_merchant.get(m) and m not in failed_merchants
        ]
        if active_matched_merchants:
            await _emit_progress(
                on_progress,
                "checking_availability",
                {"merchants": active_matched_merchants},
            )

        all_availabilities: list[Availability] = []
        for merchant_id in active_matched_merchants:
            m_matches = matches_by_merchant[merchant_id]
            max_qty_by_sku: dict[tuple[str, str | None], int] = {}
            for match in m_matches:
                key = (match.offer.sku, match.offer.seller)
                req_qty = qty_by_demand.get(match.demand_id, 1)
                if req_qty > max_qty_by_sku.get(key, 0):
                    max_qty_by_sku[key] = req_qty
            qty_skus = [
                QtySku(sku=sku, qty=qty, seller=seller)
                for (sku, seller), qty in sorted(max_qty_by_sku.items())
            ]
            try:
                avails = await self._check_merchant_availability_batched(
                    merchant_id,
                    self.adapters[merchant_id],
                    qty_skus,
                    address,
                )
            except (GroceryHubError, TimeoutError, OSError) as exc:
                if not continue_on_merchant_error:
                    raise
                failed_merchants.add(merchant_id)
                await _record_recoverable_merchant_error(
                    merchant_id,
                    "availability",
                    exc,
                    merchant_errors=merchant_errors,
                    merchant_error_types=merchant_error_types,
                    on_progress=on_progress,
                )
                continue

            avail_by_sku = {a.sku: a for a in avails}
            all_availabilities.extend(avails)

            for sku, avail in avail_by_sku.items():
                offer_opt = known_offers_by_key.get((merchant_id, sku))
                if offer_opt is not None:
                    await self.store.async_record_offer(
                        offer_opt,
                        available=avail.deliverable,
                        deliverable=avail.deliverable,
                        source="simulation",
                    )

        # Step 5: Optimize top-K and re-simulate actual per-merchant baskets (§8.5)
        await _emit_progress(
            on_progress,
            "optimizing",
            {
                "matched_demands": len({m.demand_id for m in all_matches}),
                "total_demands": len(raw_demands),
            },
        )
        shipping_models = await self._build_shipping_models(
            matches_by_merchant,
            qty_by_demand,
            address,
            cart_policies,
            existing_carts,
            continue_on_merchant_error=continue_on_merchant_error,
            merchant_errors=merchant_errors,
            merchant_error_types=merchant_error_types,
            failed_merchants=failed_merchants,
            on_progress=on_progress,
        )

        include_warnings: list[str] = []
        for merchant_id, policy in sorted(cart_policies.items()):
            cart = existing_carts.get(merchant_id)
            if policy.policy == "include" and cart is not None and not cart.is_empty:
                include_warnings.append(
                    f"Included existing cart at {merchant_id!r} "
                    f"({len(cart.items)} item(s), {format_cop(cart.subtotal)})"
                )
        if unparsed_lines:
            include_warnings.append(
                f"{len(unparsed_lines)} request line(s) could not be parsed deterministically"
            )
        for merchant_id, err_detail in sorted(merchant_errors.items()):
            include_warnings.append(f"Merchant {merchant_id!r} skipped/degraded: {err_detail}")

        candidate_plans = optimize_top_k_plans(
            raw_demands,
            all_matches,
            all_availabilities,
            shipping_models,
            config=self.config.optimizer_config,
            quote_id=resolved_quote_id,
            generated_at=now_ts,
            expected_brands=expected_brands or None,
            warnings=include_warnings,
        )

        # Re-simulate real baskets for each candidate plan (memoized per merchant basket)
        sim_memo: dict[
            tuple[str, tuple[tuple[str, int, str | None], ...], int],
            ShippingQuote | None,
        ] = {}
        repriced_plans: list[PurchasePlan] = []
        live_quotes_recorded: list[ShippingQuote] = []

        for cand_plan in candidate_plans:
            if not cand_plan.per_merchant:
                repriced_plans.append(cand_plan)
                continue

            live_quotes_for_plan: dict[str, ShippingQuote] = {}
            for mp in cand_plan.per_merchant:
                qty_skus = _aggregate_merchant_qty_skus(mp)
                mp_policy = cart_policies.get(mp.merchant)
                existing_cart = existing_carts.get(mp.merchant)
                include_existing = (
                    mp_policy is not None
                    and mp_policy.policy == "include"
                    and existing_cart is not None
                    and existing_cart.subtotal > 0
                )
                existing_sub = (
                    existing_cart.subtotal
                    if include_existing and existing_cart is not None
                    else 0
                )
                memo_key = (
                    mp.merchant,
                    tuple((q.sku, q.qty, q.seller) for q in qty_skus),
                    existing_sub,
                )
                if memo_key not in sim_memo:
                    try:
                        used_combined = False
                        if include_existing and existing_cart is not None:
                            combined_skus = _aggregate_qty_skus(
                                [*existing_cart.to_qty_skus(), *qty_skus]
                            )
                            try:
                                raw_quote = await self.adapters[mp.merchant].estimate_shipping(
                                    combined_skus,
                                    address,
                                )
                                used_combined = True
                            except Unavailable:
                                raw_quote = await self.adapters[mp.merchant].estimate_shipping(
                                    qty_skus,
                                    address,
                                )
                            live_quotes_recorded.append(raw_quote)
                            await self.store.async_record_shipping_obs(raw_quote)
                            normalized_quote = _normalize_include_shipping_quote(
                                raw_quote,
                                existing_subtotal=existing_sub,
                                used_combined=used_combined,
                            )
                        else:
                            normalized_quote = await self.adapters[mp.merchant].estimate_shipping(
                                qty_skus,
                                address,
                            )
                            live_quotes_recorded.append(normalized_quote)
                            await self.store.async_record_shipping_obs(normalized_quote)
                        sim_memo[memo_key] = normalized_quote
                    except (GroceryHubError, TimeoutError, OSError) as exc:
                        if not continue_on_merchant_error:
                            raise
                        sim_memo[memo_key] = None
                        await _record_recoverable_merchant_error(
                            mp.merchant,
                            "shipping",
                            exc,
                            merchant_errors=merchant_errors,
                            merchant_error_types=merchant_error_types,
                            on_progress=on_progress,
                        )
                memo_quote = sim_memo[memo_key]
                if memo_quote is not None:
                    live_quotes_for_plan[mp.merchant] = memo_quote

            repriced_plans.append(
                reprice_plan_with_live_shipping(
                    cand_plan,
                    live_quotes_for_plan,
                    config=self.config.optimizer_config,
                )
            )

        best_plan = min(
            repriced_plans,
            key=lambda p: (
                len(p.unfulfilled),
                p.total,
                len(p.per_merchant),
                tuple(mp.merchant for mp in p.per_merchant),
                p.basket_hash,
            ),
        )

        # Strict final internal plan audit via local LLM prior to approval
        if (
            self.llm_assistant is not None
            and self.config.strict_plan_audit
            and best_plan.per_merchant
        ):
            audit_res = await self.llm_assistant.audit_purchase_plan(
                best_plan,
                raw_demands,
                grocy_by_id,
            )
            if audit_res is not None:
                if not audit_res.approved_ok and audit_res.issues:
                    audit_warnings = [
                        f"🤖 Auditoría LLM [{issue.merchant_id}/{issue.sku}]: {issue.reason}"
                        for issue in audit_res.issues
                    ]
                    best_plan = replace(
                        best_plan,
                        warnings=(*best_plan.warnings, *audit_warnings),
                    )
                await self.store.async_record_audit(
                    "planner",
                    "llm_plan_audit",
                    (
                        f"quote_id={best_plan.quote_id} approved_ok={audit_res.approved_ok} "
                        f"issues={len(audit_res.issues)}"
                    ),
                    ts=now_ts,
                )

        # Compute deliverable runner-up Offer per demand for unit-price transparency
        winning_key_by_demand: dict[str, tuple[str, str]] = {
            item.demand_id: (mp.merchant, item.sku)
            for mp in best_plan.per_merchant
            for item in mp.items
        }
        deliverable_keys = {
            (a.merchant_id, a.sku) for a in all_availabilities if a.deliverable
        }
        demands_by_id = {d.request_item_id: d for d in raw_demands}
        runner_up_by_demand: dict[str, Offer] = {}
        for d_id, win_key in winning_key_by_demand.items():
            d_obj = demands_by_id.get(d_id)
            if d_obj is None:
                continue
            alt_candidates = [
                m
                for m in all_matches
                if m.demand_id == d_id
                and (m.offer.merchant_id, m.offer.sku) != win_key
                and (not self.config.optimizer_config.require_auto_match or m.auto)
                and (
                    not self.config.optimizer_config.require_availability_record
                    or (m.offer.merchant_id, m.offer.sku) in deliverable_keys
                )
            ]
            if not alt_candidates:
                continue
            if d_obj.brand_policy == "brand_agnostic":
                alt_candidates.sort(
                    key=lambda m: (
                        0 if m.level != "same_brand_other_size" else 1,
                        m.offer.unit_price_norm
                        if m.offer.unit_price_norm is not None
                        else m.offer.price,
                        m.offer.price,
                        m.offer.merchant_id,
                        m.offer.sku,
                    )
                )
            else:
                alt_candidates.sort(
                    key=lambda m: (m.offer.price, m.offer.merchant_id, m.offer.sku)
                )
            alt_offer = alt_candidates[0].offer
            if alt_offer.unit_price_norm is None or alt_offer.norm_unit is None:
                alt_offer = normalize_offer(alt_offer)
            runner_up_by_demand[d_id] = alt_offer

        # Step 8: Persist quote and audit log
        await self.store.async_save_quote(
            best_plan.quote_id,
            request_payload,
            best_plan,
            status="proposed",
            created_at=now_ts,
        )
        await self.store.async_save_quote_metadata(
            best_plan.quote_id,
            availabilities=all_availabilities,
            shipping_quotes=live_quotes_recorded,
            cart_policies=cart_policies,
            updated_at=now_ts,
        )
        await self.store.async_record_audit(
            "planner",
            "quote_generated",
            (
                f"quote_id={best_plan.quote_id} total={best_plan.total} "
                f"merchants={len(best_plan.per_merchant)} unfulfilled={len(best_plan.unfulfilled)}"
            ),
            ts=now_ts,
        )

        return QuoteResult(
            plan=best_plan,
            demands=tuple(raw_demands),
            unparsed_lines=tuple(unparsed_lines),
            cart_policies=cart_policies,
            existing_carts=existing_carts,
            candidate_plans=tuple(repriced_plans),
            proposed_grocy_products=tuple(proposed_grocy),
            pending_question_ids=tuple(dict.fromkeys(pending_qids)),
            availabilities=tuple(all_availabilities),
            live_shipping_quotes=tuple(live_quotes_recorded),
            merchant_errors=dict(merchant_errors),
            merchant_error_types=dict(merchant_error_types),
            runner_up_by_demand=runner_up_by_demand,
        )

    async def request_plan_approval(
        self,
        plan: PurchasePlan,
        *,
        availabilities: Sequence[Availability] = (),
        shipping_quotes: Sequence[ShippingQuote] = (),
        check_staleness: bool = True,
        runner_ups: Mapping[str, Offer] | None = None,
    ) -> PlanApproval:
        """Ask the owner to explicitly approve a generated PurchasePlan."""
        return await request_plan_approval(
            plan,
            self.dialog,
            timeout_s=self.config.plan_approval_timeout_s,
            now=self._clock(),
            config=self.config,
            availabilities=availabilities,
            shipping_quotes=shipping_quotes,
            check_staleness=check_staleness,
            runner_ups=runner_ups,
        )

    async def populate_carts(
        self,
        plan: PurchasePlan,
        policies: Mapping[str, CartPolicyChoice],
        approval: PlanApproval | None,
        *,
        check_staleness: bool = True,
        availabilities: Sequence[Availability] = (),
        shipping_quotes: Sequence[ShippingQuote] = (),
        skip_leave_non_empty: bool = True,
    ) -> dict[str, CartSnapshot]:
        """Populate carts after INV-2 dual approval and staleness checks."""
        return await populate_carts(
            plan,
            policies,
            approval,
            self.adapters,
            store=self.store,
            now=self._clock(),
            config=self.config,
            check_staleness=check_staleness,
            availabilities=availabilities,
            shipping_quotes=shipping_quotes,
            skip_leave_non_empty=skip_leave_non_empty,
        )

    async def restore_cart_from_snapshot(
        self,
        merchant_id: str,
        snapshot_id: str | None = None,
    ) -> CartSnapshot:
        """One-tap restore of a persisted CartSnapshot for merchant_id."""
        adapter = self.adapters.get(merchant_id)
        if adapter is None:
            raise Unavailable(
                f"No adapter configured for merchant {merchant_id!r}",
                merchant_id=merchant_id,
            )
        return await restore_cart_from_snapshot(
            merchant_id,
            snapshot_id,
            adapter,
            self.store,
            now=self._clock(),
        )
