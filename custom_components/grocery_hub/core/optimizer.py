"""Deterministic multi-merchant grocery basket optimizer (§9, NFR-3, INV-8)."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from collections.abc import Set as AbstractSet
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import ROUND_CEILING, Decimal
from itertools import combinations
from types import MappingProxyType
from typing import Final

from .models import (
    Availability,
    Demand,
    Match,
    MatchLevel,
    MerchantPlan,
    PlanAlternative,
    PlanItem,
    PurchasePlan,
    ShippingQuote,
    UnfulfilledItem,
    UnfulfilledReason,
    compute_basket_hash,
)
from .money import Money, ensure_money, format_cop, multiply_money, sum_money

EXACT_MATCH_LEVELS: Final[frozenset[MatchLevel]] = frozenset({"exact_sku", "ean"})
ALL_MATCH_LEVELS: Final[frozenset[MatchLevel]] = frozenset(
    {
        "exact_sku",
        "ean",
        "same_brand_variant",
        "same_brand_other_size",
        "substitute",
    }
)
DEFAULT_SUBSTITUTION_PENALTIES: Final[Mapping[MatchLevel, Money]] = MappingProxyType(
    {
        "exact_sku": 0,
        "ean": 0,
        "same_brand_variant": 100,
        "same_brand_other_size": 500,
        "substitute": 2_000,
    }
)

_MAX_EXHAUSTIVE_PAIR_CANDIDATES: Final[int] = 30
_EPOCH_UTC: Final[datetime] = datetime(1970, 1, 1, tzinfo=UTC)


def _ensure_strict_int(value: object, *, field_name: str, minimum: int = 0) -> int:
    """Validate a strict integer >= minimum (rejecting bool and float)."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{field_name} must be int, got {type(value).__name__}")
    if value < minimum:
        raise ValueError(f"{field_name} must be >= {minimum}, got {value}")
    return value


def compute_max_total(total: Money, *, tolerance_bps: int = 200) -> Money:
    """Compute INV-7 max_total = total * (1 + tolerance_bps / 10_000) using integer math."""
    checked_total = ensure_money(total, field_name="total")
    checked_bps = _ensure_strict_int(tolerance_bps, field_name="tolerance_bps", minimum=0)
    return ensure_money(
        (checked_total * (10_000 + checked_bps) + 5_000) // 10_000,
        field_name="max_total",
    )


@dataclass(frozen=True, slots=True)
class MerchantShippingModel:
    """Deterministic per-merchant shipping fee, min-order, and free-over schedule."""

    merchant_id: str
    tiers: tuple[tuple[Money, Money], ...] = ()
    default_fee: Money = 0
    free_over: Money | None = None
    min_order: Money | None = None
    eta_text: str | None = None

    def __post_init__(self) -> None:
        if not self.merchant_id:
            raise ValueError("MerchantShippingModel.merchant_id must be non-empty")
        ensure_money(self.default_fee, field_name="MerchantShippingModel.default_fee")
        if self.free_over is not None:
            ensure_money(self.free_over, field_name="MerchantShippingModel.free_over")
        if self.min_order is not None:
            ensure_money(self.min_order, field_name="MerchantShippingModel.min_order")

        deduped_tiers: dict[Money, Money] = {}
        for idx, (min_sub, fee) in enumerate(self.tiers):
            checked_sub = ensure_money(
                min_sub, field_name=f"MerchantShippingModel.tiers[{idx}][0]"
            )
            checked_fee = ensure_money(
                fee, field_name=f"MerchantShippingModel.tiers[{idx}][1]"
            )
            deduped_tiers[checked_sub] = checked_fee

        sorted_tiers = tuple(sorted(deduped_tiers.items(), key=lambda pair: pair[0]))
        object.__setattr__(self, "tiers", sorted_tiers)

    def fee_for_subtotal(self, subtotal: Money) -> Money:
        """Return integer centavos shipping fee for subtotal (0 for empty basket)."""
        checked = ensure_money(subtotal, field_name="subtotal")
        if checked == 0:
            return 0
        if self.free_over is not None and checked >= self.free_over:
            return 0

        matched_fee: Money | None = None
        for min_sub, fee in self.tiers:
            if min_sub <= checked:
                matched_fee = fee
            else:
                break
        return self.default_fee if matched_fee is None else matched_fee

    def meets_min_order(self, subtotal: Money) -> bool:
        """Return True if basket is empty or satisfies min_order."""
        checked = ensure_money(subtotal, field_name="subtotal")
        if checked == 0 or self.min_order is None:
            return True
        return checked >= self.min_order

    def free_shipping_gap(self, subtotal: Money) -> Money:
        """Return remaining centavos needed to reach free_over (0 if none or met)."""
        checked = ensure_money(subtotal, field_name="subtotal")
        if self.free_over is None or checked >= self.free_over:
            return 0
        return self.free_over - checked

    def next_lower_fee_thresholds(self, subtotal: Money) -> tuple[Money, ...]:
        """Return strictly higher subtotal thresholds that reduce shipping fee."""
        checked = ensure_money(subtotal, field_name="subtotal")
        current_fee = self.fee_for_subtotal(checked)
        if current_fee == 0:
            return ()

        thresholds: list[Money] = [
            min_sub
            for min_sub, fee in self.tiers
            if min_sub > checked and fee < current_fee
        ]
        if self.free_over is not None and self.free_over > checked:
            thresholds.append(self.free_over)
        return tuple(sorted(set(thresholds)))


def build_shipping_model_from_observations(
    obs: Sequence[ShippingQuote],
) -> MerchantShippingModel:
    """Build a MerchantShippingModel from observed ShippingQuote records."""
    if not obs:
        raise ValueError("Cannot build MerchantShippingModel from empty observations")

    merchant_ids = {quote.merchant_id for quote in obs}
    if len(merchant_ids) != 1:
        raise ValueError(
            "All ShippingQuote observations must share the same merchant_id, "
            f"got {sorted(merchant_ids)!r}"
        )

    merchant_id = obs[0].merchant_id
    ordered = sorted(obs, key=lambda q: (q.observed_at, q.subtotal, q.fee))

    tiers_by_subtotal: dict[Money, Money] = {}
    free_over: Money | None = None
    min_order: Money | None = None
    eta_text: str | None = None

    for quote in ordered:
        tiers_by_subtotal[quote.subtotal] = quote.fee
        if quote.free_over is not None:
            free_over = quote.free_over
        if quote.min_order is not None:
            min_order = quote.min_order
        if quote.eta_text is not None:
            eta_text = quote.eta_text

    sorted_tiers = tuple(sorted(tiers_by_subtotal.items(), key=lambda pair: pair[0]))
    default_fee = sorted_tiers[0][1] if sorted_tiers else 0

    return MerchantShippingModel(
        merchant_id=merchant_id,
        tiers=sorted_tiers,
        default_fee=default_fee,
        free_over=free_over,
        min_order=min_order,
        eta_text=eta_text,
    )


def build_shipping_models_from_observations(
    obs: Sequence[ShippingQuote],
) -> dict[str, MerchantShippingModel]:
    """Group ShippingQuote observations by merchant_id into shipping models."""
    grouped: dict[str, list[ShippingQuote]] = {}
    for quote in obs:
        grouped.setdefault(quote.merchant_id, []).append(quote)
    return {
        merchant_id: build_shipping_model_from_observations(grouped[merchant_id])
        for merchant_id in sorted(grouped)
    }


@dataclass(frozen=True, slots=True)
class OptimizerConfig:
    """Configuration controlling deterministic multi-merchant optimization (§9)."""

    max_merchants: int = 3
    substitution_penalties: Mapping[MatchLevel, Money] = field(
        default_factory=lambda: DEFAULT_SUBSTITUTION_PENALTIES
    )
    max_total_tolerance_bps: int = 200
    top_k_plans: int = 3
    allowed_match_levels: frozenset[MatchLevel] | None = None
    exact_match_levels: frozenset[MatchLevel] = EXACT_MATCH_LEVELS
    require_auto_match: bool = True
    require_availability_record: bool = True
    min_savings_per_extra_merchant: Money = 0

    def __post_init__(self) -> None:
        _ensure_strict_int(
            self.max_merchants, field_name="OptimizerConfig.max_merchants", minimum=1
        )
        _ensure_strict_int(
            self.max_total_tolerance_bps,
            field_name="OptimizerConfig.max_total_tolerance_bps",
            minimum=0,
        )
        _ensure_strict_int(self.top_k_plans, field_name="OptimizerConfig.top_k_plans", minimum=1)
        ensure_money(
            self.min_savings_per_extra_merchant,
            field_name="OptimizerConfig.min_savings_per_extra_merchant",
        )

        merged_penalties: dict[MatchLevel, Money] = dict(DEFAULT_SUBSTITUTION_PENALTIES)
        for level, penalty in self.substitution_penalties.items():
            if level not in ALL_MATCH_LEVELS:
                raise ValueError(f"Invalid MatchLevel in substitution_penalties: {level!r}")
            merged_penalties[level] = ensure_money(
                penalty, field_name=f"substitution_penalties[{level!r}]"
            )
        object.__setattr__(self, "substitution_penalties", MappingProxyType(merged_penalties))

        if self.allowed_match_levels is not None:
            frozen_allowed = frozenset(self.allowed_match_levels)
            invalid = frozen_allowed - ALL_MATCH_LEVELS
            if invalid:
                raise ValueError(
                    f"Invalid MatchLevel(s) in allowed_match_levels: {sorted(invalid)}"
                )
            object.__setattr__(self, "allowed_match_levels", frozen_allowed)

        frozen_exact = frozenset(self.exact_match_levels)
        invalid_exact = frozen_exact - ALL_MATCH_LEVELS
        if invalid_exact:
            raise ValueError(
                f"Invalid MatchLevel(s) in exact_match_levels: {sorted(invalid_exact)}"
            )
        object.__setattr__(self, "exact_match_levels", frozen_exact)


@dataclass(frozen=True, slots=True)
class _CandidateOption:
    """Single best feasible offer for a (demand_id, merchant_id) pair."""

    demand_id: str
    merchant_id: str
    plan_item: PlanItem
    line_total: Money
    penalty: Money
    effective_cost: Money
    match_score: float


type _Assignment = dict[str, _CandidateOption]
type _ObjectiveKey = tuple[
    int,
    Money,
    int,
    tuple[str, ...],
    Money,
    tuple[tuple[str, str, str], ...],
]


def _demand_int_qty(demand: Demand) -> tuple[int, bool]:
    """Convert Demand.qty into integer SKU units without float rounding bugs."""
    if isinstance(demand.qty, int):
        return demand.qty, False
    dec = Decimal(str(demand.qty))
    integral = dec.to_integral_value(rounding=ROUND_CEILING)
    qty_int = max(1, int(integral))
    return qty_int, dec != integral


def _normalize_availabilities(
    availabilities: Sequence[Availability] | Mapping[tuple[str, str], Availability],
) -> dict[tuple[str, str], Availability]:
    """Normalize Availability records into a deterministic (merchant_id, sku) map."""
    if isinstance(availabilities, Mapping):
        return {key: availabilities[key] for key in sorted(availabilities)}

    normalized: dict[tuple[str, str], Availability] = {}
    ordered = sorted(
        availabilities,
        key=lambda a: (a.merchant_id, a.sku, a.checked_at, a.deliverable),
    )
    for avail in ordered:
        normalized[(avail.merchant_id, avail.sku)] = avail
    return normalized


def _is_match_policy_allowed(
    demand: Demand,
    match: Match,
    config: OptimizerConfig,
    expected_brands: Mapping[str, str] | None,
) -> bool:
    """Return True if match satisfies substitution level and brand_lock constraints."""
    if config.allowed_match_levels is not None and match.level not in config.allowed_match_levels:
        return False

    if not demand.allow_substitutes and match.level in {"same_brand_other_size", "substitute"}:
        return False

    if demand.brand_lock:
        if match.level == "substitute":
            return False
        if expected_brands is not None and demand.request_item_id in expected_brands:
            expected_brand = expected_brands[demand.request_item_id].strip().lower()
            offer_brand = match.offer.brand.strip().lower() if match.offer.brand else None
            if offer_brand is None:
                if match.level not in config.exact_match_levels:
                    return False
            elif offer_brand != expected_brand:
                return False

    return not (demand.brand_policy == "brand_locked" and match.level == "substitute")


def _is_offer_deliverable(
    match: Match,
    qty_int: int,
    avail_map: Mapping[tuple[str, str], Availability],
    *,
    require_record: bool,
) -> bool:
    """Return True if Availability allows delivering qty_int for this offer."""
    key = (match.offer.merchant_id, match.offer.sku)
    avail = avail_map.get(key)
    if avail is None:
        return not require_record
    if not avail.deliverable:
        return False
    return avail.max_qty is None or qty_int <= avail.max_qty


def _compute_merchant_subtotals(assignment: _Assignment) -> dict[str, Money]:
    """Compute integer centavos subtotal per merchant for the given assignment."""
    subtotals: dict[str, Money] = {}
    for opt in assignment.values():
        subtotals[opt.merchant_id] = subtotals.get(opt.merchant_id, 0) + opt.line_total
    return subtotals


def _objective_key(
    assignment: _Assignment,
    total_demands: int,
    shipping_models: Mapping[str, MerchantShippingModel],
) -> _ObjectiveKey:
    """Compute total deterministic objective tuple (smaller is better)."""
    unfulfilled_count = total_demands - len(assignment)
    subtotals = _compute_merchant_subtotals(assignment)
    active_merchants = tuple(sorted(subtotals))

    line_total_sum = sum_money(opt.line_total for opt in assignment.values())
    shipping_sum = sum_money(
        shipping_models[merchant_id].fee_for_subtotal(subtotals[merchant_id])
        for merchant_id in active_merchants
    )
    penalty_sum = sum_money(opt.penalty for opt in assignment.values())
    total_with_penalty = line_total_sum + shipping_sum + penalty_sum

    canonical_items = tuple(
        sorted(
            (demand_id, opt.merchant_id, opt.plan_item.sku)
            for demand_id, opt in assignment.items()
        )
    )
    return (
        unfulfilled_count,
        total_with_penalty,
        len(active_merchants),
        active_merchants,
        penalty_sum,
        canonical_items,
    )


def _assignment_is_min_order_valid(
    assignment: _Assignment,
    shipping_models: Mapping[str, MerchantShippingModel],
) -> bool:
    """Return True if every active merchant satisfies its min_order."""
    subtotals = _compute_merchant_subtotals(assignment)
    return all(
        shipping_models[merchant_id].meets_min_order(subtotal)
        for merchant_id, subtotal in subtotals.items()
    )


def _pick_best_option_in_merchants(
    demand_id: str,
    merchants: Sequence[str] | frozenset[str],
    options_by_dm: Mapping[str, Mapping[str, _CandidateOption]],
) -> _CandidateOption | None:
    """Pick the cheapest deterministic option for demand_id across allowed merchants."""
    demand_opts = options_by_dm.get(demand_id, {})
    best: _CandidateOption | None = None
    best_rank: tuple[Money, Money, Money, float, str, str, str] | None = None
    for merchant_id in merchants:
        opt = demand_opts.get(merchant_id)
        if opt is None:
            continue
        rank = (
            opt.effective_cost,
            opt.penalty,
            opt.line_total,
            -opt.match_score,
            merchant_id,
            opt.plan_item.sku,
            opt.plan_item.seller or "",
        )
        if best_rank is None or rank < best_rank:
            best_rank = rank
            best = opt
    return best


def _try_lift_merchant(
    assignment: _Assignment,
    target_merchant: str,
    options_by_dm: Mapping[str, Mapping[str, _CandidateOption]],
    shipping_models: Mapping[str, MerchantShippingModel],
    *,
    by_ratio: bool,
) -> _Assignment | None:
    """Try moving items from other merchants in the subset to satisfy target's min_order."""
    model = shipping_models[target_merchant]
    if model.min_order is None:
        return dict(assignment)

    working = dict(assignment)
    subtotals = _compute_merchant_subtotals(working)
    current_sub = subtotals.get(target_merchant, 0)
    if current_sub >= model.min_order:
        return working

    candidates: list[tuple[tuple[float, Money, Money, str], str, _CandidateOption]] = []
    for demand_id, current_opt in sorted(working.items()):
        if current_opt.merchant_id == target_merchant:
            continue
        target_opt = options_by_dm.get(demand_id, {}).get(target_merchant)
        if target_opt is None:
            continue
        delta_cost = target_opt.effective_cost - current_opt.effective_cost
        added_sub = target_opt.line_total
        ratio = delta_cost / added_sub if by_ratio else float(delta_cost)
        sort_key = (ratio, delta_cost, -added_sub, demand_id)
        candidates.append((sort_key, demand_id, target_opt))

    candidates.sort(key=lambda item: item[0])

    for _, demand_id, target_opt in candidates:
        if current_sub >= model.min_order:
            break
        old_opt = working[demand_id]
        # Any new min_order violation on the source merchant is resolved recursively.
        working[demand_id] = target_opt
        current_sub += target_opt.line_total
        subtotals[old_opt.merchant_id] -= old_opt.line_total
        subtotals[target_merchant] = current_sub

    # Also include unfulfilled demands in active_pool if target carries them
    if current_sub < model.min_order:
        for demand_id in sorted(options_by_dm):
            if demand_id in working:
                continue
            target_opt = options_by_dm[demand_id].get(target_merchant)
            if target_opt is None:
                continue
            working[demand_id] = target_opt
            current_sub += target_opt.line_total
            if current_sub >= model.min_order:
                break

    if current_sub < model.min_order:
        return None
    return working


def _enforce_min_order(
    assignment: _Assignment,
    active_pool: frozenset[str],
    options_by_dm: Mapping[str, Mapping[str, _CandidateOption]],
    shipping_models: Mapping[str, MerchantShippingModel],
    total_demands: int,
    depth: int = 0,
) -> tuple[_Assignment, _ObjectiveKey]:
    """Resolve all under-minimum merchants by branching over lift vs drop."""
    subtotals = _compute_merchant_subtotals(assignment)
    under_min = [
        merchant_id
        for merchant_id in sorted(subtotals)
        if not shipping_models[merchant_id].meets_min_order(subtotals[merchant_id])
    ]
    if not under_min:
        return assignment, _objective_key(assignment, total_demands, shipping_models)

    best_assignment: _Assignment | None = None
    best_obj: _ObjectiveKey | None = None

    target_merchant = under_min[0]

    # Branch 1: drop target_merchant from active_pool and reassign its items
    remaining_pool = active_pool - {target_merchant}
    dropped_assignment: _Assignment = {}
    for demand_id, opt in sorted(assignment.items()):
        if opt.merchant_id != target_merchant:
            dropped_assignment[demand_id] = opt
        else:
            replacement = _pick_best_option_in_merchants(
                demand_id, sorted(remaining_pool), options_by_dm
            )
            if replacement is not None:
                dropped_assignment[demand_id] = replacement

    cand_assign, cand_obj = _enforce_min_order(
        dropped_assignment,
        remaining_pool,
        options_by_dm,
        shipping_models,
        total_demands,
        depth + 1,
    )
    best_assignment = cand_assign
    best_obj = cand_obj

    # Branch 2: lift target_merchant to min_order using items from other merchants in active_pool
    if depth < 8:
        for by_ratio in (True, False):
            lifted = _try_lift_merchant(
                assignment,
                target_merchant,
                options_by_dm,
                shipping_models,
                by_ratio=by_ratio,
            )
            if lifted is None:
                continue
            new_subtotals = _compute_merchant_subtotals(lifted)
            # Guard against ping-ponging by requiring strictly fewer under-min or higher subtotal
            new_under_min = [
                m
                for m in sorted(new_subtotals)
                if not shipping_models[m].meets_min_order(new_subtotals[m])
            ]
            if target_merchant in new_under_min:
                continue
            cand_lifted, cand_lifted_obj = _enforce_min_order(
                lifted,
                active_pool,
                options_by_dm,
                shipping_models,
                total_demands,
                depth + 1,
            )
            if best_obj is None or cand_lifted_obj < best_obj:
                best_assignment = cand_lifted
                best_obj = cand_lifted_obj

    assert best_assignment is not None
    assert best_obj is not None
    return best_assignment, best_obj


def _build_multi_item_threshold_candidate(
    assignment: _Assignment,
    target_merchant: str,
    target_threshold: Money,
    options_by_dm: Mapping[str, Mapping[str, _CandidateOption]],
    shipping_models: Mapping[str, MerchantShippingModel],
    *,
    by_ratio: bool,
) -> _Assignment | None:
    """Greedily move items to target_merchant until subtotal reaches target_threshold."""
    subtotals = _compute_merchant_subtotals(assignment)
    current_sub = subtotals.get(target_merchant, 0)
    if current_sub >= target_threshold:
        return None

    candidates: list[tuple[tuple[float, Money, Money, str], str, _CandidateOption]] = []
    for demand_id, current_opt in sorted(assignment.items()):
        if current_opt.merchant_id == target_merchant:
            continue
        target_opt = options_by_dm.get(demand_id, {}).get(target_merchant)
        if target_opt is None:
            continue
        delta_cost = target_opt.effective_cost - current_opt.effective_cost
        added_sub = target_opt.line_total
        ratio = max(0, delta_cost) / added_sub if by_ratio else float(delta_cost)
        sort_key = (ratio, delta_cost, -added_sub, demand_id)
        candidates.append((sort_key, demand_id, target_opt))

    candidates.sort(key=lambda item: item[0])

    working = dict(assignment)
    working_subs = dict(subtotals)

    for _, demand_id, target_opt in candidates:
        if working_subs.get(target_merchant, 0) >= target_threshold:
            break
        old_opt = working[demand_id]
        old_merchant = old_opt.merchant_id
        new_old_sub = working_subs[old_merchant] - old_opt.line_total
        if not shipping_models[old_merchant].meets_min_order(new_old_sub):
            continue
        working[demand_id] = target_opt
        working_subs[old_merchant] = new_old_sub
        working_subs[target_merchant] = working_subs.get(target_merchant, 0) + target_opt.line_total

    if working_subs.get(target_merchant, 0) < target_threshold:
        return None
    if not _assignment_is_min_order_valid(working, shipping_models):
        return None
    return working


def _local_search_thresholds(
    assignment: _Assignment,
    options_by_dm: Mapping[str, Mapping[str, _CandidateOption]],
    shipping_models: Mapping[str, MerchantShippingModel],
    total_demands: int,
) -> tuple[_Assignment, _ObjectiveKey]:
    """Improve an assignment via single-item, pair, and threshold-top-up moves."""
    current = dict(assignment)
    current_obj = _objective_key(current, total_demands, shipping_models)

    while True:
        subtotals = _compute_merchant_subtotals(current)
        active_merchants = sorted(subtotals)
        if len(active_merchants) < 2:
            break

        # Fast-path: if every active merchant has 0 shipping fee and min_orders are valid,
        # no shipping-threshold move can reduce shipping fees further.
        has_nonzero_shipping = any(
            shipping_models[m].fee_for_subtotal(subtotals[m]) > 0 for m in active_merchants
        )
        if not has_nonzero_shipping:
            break

        best_candidate: _Assignment | None = None
        best_obj = current_obj

        # 1. Single-item moves between active merchants
        for demand_id, current_opt in sorted(current.items()):
            demand_opts = options_by_dm.get(demand_id, {})
            for target_m in active_merchants:
                if target_m == current_opt.merchant_id:
                    continue
                target_opt = demand_opts.get(target_m)
                if target_opt is None:
                    continue
                trial = dict(current)
                trial[demand_id] = target_opt
                if not _assignment_is_min_order_valid(trial, shipping_models):
                    continue
                trial_obj = _objective_key(trial, total_demands, shipping_models)
                if trial_obj < best_obj:
                    best_obj = trial_obj
                    best_candidate = trial

        # 2. Pair moves and multi-item threshold-reach moves into each below-threshold merchant
        for target_m in active_merchants:
            model = shipping_models[target_m]
            target_sub = subtotals[target_m]
            if model.fee_for_subtotal(target_sub) == 0:
                continue

            pair_pool: list[tuple[tuple[Money, Money, str], str, _CandidateOption]] = []
            for demand_id, current_opt in sorted(current.items()):
                if current_opt.merchant_id == target_m:
                    continue
                target_opt = options_by_dm.get(demand_id, {}).get(target_m)
                if target_opt is None:
                    continue
                delta_cost = target_opt.effective_cost - current_opt.effective_cost
                pair_pool.append(
                    ((delta_cost, -target_opt.line_total, demand_id), demand_id, target_opt)
                )

            if len(pair_pool) >= 2:
                pair_pool.sort(key=lambda entry: entry[0])
                bounded_pool = pair_pool[:_MAX_EXHAUSTIVE_PAIR_CANDIDATES]
                for (_, d1, opt1), (_, d2, opt2) in combinations(bounded_pool, 2):
                    trial = dict(current)
                    trial[d1] = opt1
                    trial[d2] = opt2
                    if not _assignment_is_min_order_valid(trial, shipping_models):
                        continue
                    trial_obj = _objective_key(trial, total_demands, shipping_models)
                    if trial_obj < best_obj:
                        best_obj = trial_obj
                        best_candidate = trial

            for threshold in model.next_lower_fee_thresholds(target_sub):
                for by_ratio in (True, False):
                    multi_trial = _build_multi_item_threshold_candidate(
                        current,
                        target_m,
                        threshold,
                        options_by_dm,
                        shipping_models,
                        by_ratio=by_ratio,
                    )
                    if multi_trial is None:
                        continue
                    trial_obj = _objective_key(multi_trial, total_demands, shipping_models)
                    if trial_obj < best_obj:
                        best_obj = trial_obj
                        best_candidate = multi_trial

        if best_candidate is None:
            break
        current = best_candidate
        current_obj = best_obj

    return current, current_obj


def _build_merchant_plans(
    assignment: _Assignment,
    shipping_models: Mapping[str, MerchantShippingModel],
) -> tuple[MerchantPlan, ...]:
    """Construct canonically ordered MerchantPlan tuples from an assignment."""
    items_by_merchant: dict[str, list[PlanItem]] = {}
    for opt in assignment.values():
        items_by_merchant.setdefault(opt.merchant_id, []).append(opt.plan_item)

    merchant_plans: list[MerchantPlan] = []
    for merchant_id in sorted(items_by_merchant):
        sorted_items = tuple(
            sorted(
                items_by_merchant[merchant_id],
                key=lambda item: (item.demand_id, item.sku, item.seller or ""),
            )
        )
        subtotal = sum_money(item.line_total for item in sorted_items)
        model = shipping_models[merchant_id]
        shipping_fee = model.fee_for_subtotal(subtotal)
        free_gap = model.free_shipping_gap(subtotal)
        merchant_plans.append(
            MerchantPlan(
                merchant=merchant_id,
                subtotal=subtotal,
                shipping_fee=shipping_fee,
                eta=model.eta_text,
                free_shipping_gap=free_gap,
                items=sorted_items,
            )
        )
    return tuple(merchant_plans)


def _derive_deterministic_quote_id(
    demands: Sequence[Demand],
    options_by_dm: Mapping[str, Mapping[str, _CandidateOption]],
    shipping_models: Mapping[str, MerchantShippingModel],
    config: OptimizerConfig,
) -> str:
    """Generate a deterministic quote_id when caller does not supply one."""
    payload = {
        "demands": [
            d.to_dict() for d in sorted(demands, key=lambda item: item.request_item_id)
        ],
        "options": [
            {
                "demand_id": d_id,
                "merchant_id": m_id,
                "sku": opt.plan_item.sku,
                "line_total": opt.line_total,
                "penalty": opt.penalty,
            }
            for d_id in sorted(options_by_dm)
            for m_id, opt in sorted(options_by_dm[d_id].items())
        ],
        "shipping": [
            {
                "merchant_id": m_id,
                "tiers": [list(t) for t in shipping_models[m_id].tiers],
                "default_fee": shipping_models[m_id].default_fee,
                "free_over": shipping_models[m_id].free_over,
                "min_order": shipping_models[m_id].min_order,
            }
            for m_id in sorted(shipping_models)
        ],
        "max_merchants": config.max_merchants,
        **(
            {"min_savings_per_extra_merchant": config.min_savings_per_extra_merchant}
            if config.min_savings_per_extra_merchant > 0
            else {}
        ),
    }
    digest = hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    return f"quote-{digest[:12]}"


def _derive_deterministic_timestamp(
    matches: Sequence[Match],
    avail_map: Mapping[tuple[str, str], Availability],
) -> datetime:
    """Derive deterministic generated_at from latest observation timestamp or epoch."""
    timestamps: list[datetime] = [m.offer.observed_at for m in matches]
    timestamps.extend(avail.checked_at for avail in avail_map.values())
    return max(timestamps) if timestamps else _EPOCH_UTC


def _assemble_purchase_plan(
    *,
    assignment: _Assignment,
    demands: Sequence[Demand],
    pre_unfulfilled: Mapping[str, UnfulfilledReason],
    demand_has_min_order_merchant: Mapping[str, bool],
    shipping_models: Mapping[str, MerchantShippingModel],
    config: OptimizerConfig,
    quote_id: str,
    generated_at: datetime,
    base_warnings: Sequence[str],
    alternatives: tuple[PlanAlternative, ...] = (),
) -> PurchasePlan:
    """Assemble a validated PurchasePlan with deterministic ordering and hash."""
    per_merchant = _build_merchant_plans(assignment, shipping_models)
    total = sum_money(mp.subtotal + mp.shipping_fee for mp in per_merchant)
    max_total = compute_max_total(total, tolerance_bps=config.max_total_tolerance_bps)
    basket_hash = compute_basket_hash(per_merchant, currency="COP")

    unfulfilled_items: list[UnfulfilledItem] = []
    extra_warnings: list[str] = list(base_warnings)

    for demand in sorted(demands, key=lambda d: d.request_item_id):
        d_id = demand.request_item_id
        if d_id in assignment:
            continue
        if d_id in pre_unfulfilled:
            reason = pre_unfulfilled[d_id]
        elif demand_has_min_order_merchant.get(d_id, False):
            reason = "below_min_order"
        else:
            reason = "not_found"
            extra_warnings.append(
                f"Demand {d_id!r} excluded by max_merchants={config.max_merchants} cap"
            )
        unfulfilled_items.append(UnfulfilledItem(demand_id=d_id, reason=reason))

    unfulfilled_tuple = tuple(
        sorted(unfulfilled_items, key=lambda u: (u.demand_id, u.reason))
    )

    if unfulfilled_tuple:
        needs_conf_count = sum(1 for u in unfulfilled_tuple if u.reason == "needs_confirmation")
        below_min_count = sum(1 for u in unfulfilled_tuple if u.reason == "below_min_order")
        undeliv_count = sum(1 for u in unfulfilled_tuple if u.reason == "undeliverable")
        not_found_count = sum(1 for u in unfulfilled_tuple if u.reason == "not_found")
        if needs_conf_count:
            extra_warnings.append(f"{needs_conf_count} item(s) require owner match confirmation")
        if below_min_count:
            extra_warnings.append(
                f"{below_min_count} item(s) unfulfilled due to merchant min_order"
            )
        if undeliv_count:
            extra_warnings.append(f"{undeliv_count} item(s) undeliverable to target address")
        if not_found_count:
            extra_warnings.append(f"{not_found_count} item(s) had no feasible merchant offer")

    deduped_warnings = tuple(dict.fromkeys(extra_warnings))

    return PurchasePlan(
        quote_id=quote_id,
        generated_at=generated_at,
        total=total,
        basket_hash=basket_hash,
        max_total=max_total,
        per_merchant=per_merchant,
        unfulfilled=unfulfilled_tuple,
        alternatives=alternatives,
        warnings=deduped_warnings,
        currency="COP",
    )


def _format_plan_summary(
    *,
    label: str,
    assignment: _Assignment,
    per_merchant: Sequence[MerchantPlan],
    total_demands: int,
    delta_vs_plan: Money,
) -> str:
    """Create a deterministic human-readable PlanAlternative summary."""
    merchants_str = ", ".join(mp.merchant for mp in per_merchant) or "none"
    fulfilled = len(assignment)
    if delta_vs_plan > 0:
        diff_str = f" (+{format_cop(delta_vs_plan)})"
    elif delta_vs_plan < 0:
        diff_str = f" (-{format_cop(-delta_vs_plan)})"
    else:
        diff_str = " (same total)"
    return f"{label} ({merchants_str}): {fulfilled}/{total_demands} items{diff_str}"


def _fails_extra_merchant_savings_guard(
    entry: tuple[_ObjectiveKey, _Assignment, tuple[MerchantPlan, ...], Money],
    all_entries: Sequence[
        tuple[_ObjectiveKey, _Assignment, tuple[MerchantPlan, ...], Money]
    ],
    min_savings_per_extra_merchant: Money,
) -> bool:
    """Return True if extra merchant(s) fail the min_savings_per_extra_merchant guard."""
    if min_savings_per_extra_merchant <= 0:
        return False
    obj, _, per_merchant, _ = entry
    merchant_count = len(per_merchant)
    if merchant_count <= 1:
        return False
    unfulfilled_count = obj[0]
    effective_cost = obj[1]
    for other_obj, _, other_pm, _ in all_entries:
        other_count = len(other_pm)
        if other_count == 0 or other_count >= merchant_count:
            continue
        if other_obj[0] > unfulfilled_count:
            continue
        required_savings = (merchant_count - other_count) * min_savings_per_extra_merchant
        if other_obj[1] - effective_cost < required_savings:
            return True
    return False


def find_exclusive_demands_by_merchant(
    plan: PurchasePlan,
    candidates: (
        Sequence[Match] | Mapping[str, Sequence[Match] | Sequence[str] | AbstractSet[str]]
    ),
) -> dict[str, tuple[str, ...]]:
    """Return demand_ids available only at each merchant among the plan's merchants."""
    plan_merchants = {mp.merchant for mp in plan.per_merchant}
    if not plan_merchants:
        return {}

    merchants_by_demand: dict[str, set[str]] = {}
    if isinstance(candidates, Mapping):
        for demand_id, entries in candidates.items():
            bucket = merchants_by_demand.setdefault(demand_id, set())
            for entry in entries:
                m_id = entry.offer.merchant_id if isinstance(entry, Match) else entry
                if m_id in plan_merchants:
                    bucket.add(m_id)
    else:
        for match in candidates:
            if match.offer.merchant_id in plan_merchants:
                merchants_by_demand.setdefault(match.demand_id, set()).add(
                    match.offer.merchant_id
                )

    exclusive: dict[str, tuple[str, ...]] = {}
    for mp in sorted(plan.per_merchant, key=lambda item: item.merchant):
        exclusive_ids = sorted(
            {
                item.demand_id
                for item in mp.items
                if merchants_by_demand.get(item.demand_id) == {mp.merchant}
            }
        )
        exclusive[mp.merchant] = tuple(exclusive_ids)
    return exclusive


def optimize_top_k_plans(
    demands: Sequence[Demand],
    matches: Sequence[Match],
    availabilities: Sequence[Availability] | Mapping[tuple[str, str], Availability],
    shipping_models: Mapping[str, MerchantShippingModel],
    *,
    config: OptimizerConfig | None = None,
    quote_id: str | None = None,
    generated_at: datetime | None = None,
    expected_brands: Mapping[str, str] | None = None,
    warnings: Sequence[str] = (),
) -> list[PurchasePlan]:
    """Compute top-K deterministic PurchasePlans sorted by total cost and fewest merchants."""
    cfg = OptimizerConfig() if config is None else config

    seen_demand_ids: set[str] = set()
    demands_by_id: dict[str, Demand] = {}
    base_warnings: list[str] = list(warnings)
    demand_qty_int: dict[str, int] = {}

    for demand in demands:
        if demand.request_item_id in seen_demand_ids:
            raise ValueError(f"Duplicate Demand.request_item_id: {demand.request_item_id!r}")
        seen_demand_ids.add(demand.request_item_id)
        demands_by_id[demand.request_item_id] = demand
        qty_int, was_rounded = _demand_int_qty(demand)
        demand_qty_int[demand.request_item_id] = qty_int
        if was_rounded:
            base_warnings.append(
                f"Rounded fractional quantity {demand.qty} up to {qty_int} "
                f"for {demand.request_item_id!r}"
            )

    avail_map = _normalize_availabilities(availabilities)

    matches_by_demand: dict[str, list[Match]] = {d_id: [] for d_id in demands_by_id}
    for match in matches:
        if match.demand_id in matches_by_demand:
            matches_by_demand[match.demand_id].append(match)

    pre_unfulfilled: dict[str, UnfulfilledReason] = {}
    options_by_dm: dict[str, dict[str, _CandidateOption]] = {}
    best_rank_by_dm: dict[tuple[str, str], tuple[int, int, float, float, str, str]] = {}
    demand_has_min_order_merchant: dict[str, bool] = {}

    for demand_id in sorted(demands_by_id):
        demand = demands_by_id[demand_id]
        raw_matches = matches_by_demand[demand_id]
        if not raw_matches:
            pre_unfulfilled[demand_id] = "not_found"
            continue

        policy_matches = [
            m for m in raw_matches if _is_match_policy_allowed(demand, m, cfg, expected_brands)
        ]
        if not policy_matches:
            pre_unfulfilled[demand_id] = "not_found"
            continue

        qty_int = demand_qty_int[demand_id]
        deliverable_matches = [
            m
            for m in policy_matches
            if _is_offer_deliverable(
                m,
                qty_int,
                avail_map,
                require_record=cfg.require_availability_record,
            )
        ]
        if not deliverable_matches:
            pre_unfulfilled[demand_id] = "undeliverable"
            continue

        confirmed_matches = (
            [m for m in deliverable_matches if m.auto]
            if cfg.require_auto_match
            else deliverable_matches
        )
        if not confirmed_matches:
            pre_unfulfilled[demand_id] = "needs_confirmation"
            continue

        has_min_order = False
        for match in confirmed_matches:
            merchant_id = match.offer.merchant_id
            if merchant_id not in shipping_models:
                raise ValueError(
                    f"Missing MerchantShippingModel for merchant {merchant_id!r}"
                )
            model = shipping_models[merchant_id]
            if model.min_order is not None and model.min_order > 0:
                has_min_order = True

            line_total = multiply_money(match.offer.price, qty_int)
            if demand.brand_policy == "brand_agnostic":
                penalty = 0 if match.level != "same_brand_other_size" else 500
            else:
                penalty = cfg.substitution_penalties[match.level]
            effective_cost = line_total + penalty
            plan_item = PlanItem(
                demand_id=demand_id,
                grocy_product_id=demand.grocy_product_id,
                sku=match.offer.sku,
                name=match.offer.name,
                qty=qty_int,
                unit_price=match.offer.price,
                unit_price_norm=match.offer.unit_price_norm,
                norm_unit=match.offer.norm_unit,
                line_total=line_total,
                match_level=match.level,
                substitution=match.level not in cfg.exact_match_levels,
                observed_at=match.offer.observed_at,
                seller=match.offer.seller,
            )
            opt = _CandidateOption(
                demand_id=demand_id,
                merchant_id=merchant_id,
                plan_item=plan_item,
                line_total=line_total,
                penalty=penalty,
                effective_cost=effective_cost,
                match_score=float(match.score),
            )
            if demand.brand_policy == "brand_agnostic":
                in_band_rank = 0 if match.level != "same_brand_other_size" else 1
                unit_rank = (
                    match.offer.unit_price_norm
                    if match.offer.unit_price_norm is not None
                    else match.offer.price
                )
                rank: tuple[int, int, float, float, str, str] = (
                    in_band_rank,
                    unit_rank,
                    -float(match.score),
                    float(line_total),
                    match.offer.sku,
                    match.offer.seller or "",
                )
            else:
                rank = (
                    effective_cost,
                    penalty,
                    float(line_total),
                    -float(match.score),
                    match.offer.sku,
                    match.offer.seller or "",
                )
            dm_key = (demand_id, merchant_id)
            if dm_key not in best_rank_by_dm or rank < best_rank_by_dm[dm_key]:
                best_rank_by_dm[dm_key] = rank
                options_by_dm.setdefault(demand_id, {})[merchant_id] = opt

        demand_has_min_order_merchant[demand_id] = has_min_order

    resolved_quote_id = (
        quote_id
        if quote_id is not None
        else _derive_deterministic_quote_id(demands, options_by_dm, shipping_models, cfg)
    )
    resolved_generated_at = (
        generated_at
        if generated_at is not None
        else _derive_deterministic_timestamp(matches, avail_map)
    )

    feasible_merchants = sorted(
        {m_id for dm_opts in options_by_dm.values() for m_id in dm_opts}
    )

    if not feasible_merchants:
        empty_plan = _assemble_purchase_plan(
            assignment={},
            demands=demands,
            pre_unfulfilled=pre_unfulfilled,
            demand_has_min_order_merchant=demand_has_min_order_merchant,
            shipping_models=shipping_models,
            config=cfg,
            quote_id=resolved_quote_id,
            generated_at=resolved_generated_at,
            base_warnings=base_warnings,
        )
        return [empty_plan]

    total_demands = len(demands)
    subset_limit = min(cfg.max_merchants, len(feasible_merchants))

    # Map canonical basket_hash -> (objective_key, assignment, per_merchant, total)
    distinct_solutions: dict[
        str, tuple[_ObjectiveKey, _Assignment, tuple[MerchantPlan, ...], Money]
    ] = {}
    best_single_merchant_entry: (
        tuple[_ObjectiveKey, _Assignment, tuple[MerchantPlan, ...], Money, str] | None
    ) = None

    for k in range(1, subset_limit + 1):
        for subset in combinations(feasible_merchants, k):
            subset_set = frozenset(subset)
            initial: _Assignment = {}
            for demand_id in sorted(options_by_dm):
                chosen = _pick_best_option_in_merchants(demand_id, subset, options_by_dm)
                if chosen is not None:
                    initial[demand_id] = chosen

            min_valid_assign, _ = _enforce_min_order(
                initial,
                subset_set,
                options_by_dm,
                shipping_models,
                total_demands,
            )
            improved_assign, improved_obj = _local_search_thresholds(
                min_valid_assign,
                options_by_dm,
                shipping_models,
                total_demands,
            )

            per_merchant = _build_merchant_plans(improved_assign, shipping_models)
            b_hash = compute_basket_hash(per_merchant, currency="COP")
            plan_total = sum_money(mp.subtotal + mp.shipping_fee for mp in per_merchant)

            if b_hash not in distinct_solutions or improved_obj < distinct_solutions[b_hash][0]:
                distinct_solutions[b_hash] = (
                    improved_obj,
                    improved_assign,
                    per_merchant,
                    plan_total,
                )

            if len(per_merchant) == 1 and (
                best_single_merchant_entry is None
                or improved_obj < best_single_merchant_entry[0]
            ):
                best_single_merchant_entry = (
                    improved_obj,
                    improved_assign,
                    per_merchant,
                    plan_total,
                    b_hash,
                )

    all_entries = list(distinct_solutions.values())
    ranked_entries = sorted(
        distinct_solutions.items(),
        key=lambda item: (
            item[1][0][0],
            _fails_extra_merchant_savings_guard(
                item[1], all_entries, cfg.min_savings_per_extra_merchant
            ),
            item[1][0][1],
            item[1][0][2],
            item[1][0][3],
            item[1][0][4],
            item[1][0][5],
            item[0],
        ),
    )
    top_entries = ranked_entries[: cfg.top_k_plans]

    plans: list[PurchasePlan] = []
    for idx, (b_hash, (_, assignment, _, plan_total)) in enumerate(top_entries):
        alts: list[PlanAlternative] = []
        seen_alt_hashes: set[str] = {b_hash}

        if (
            best_single_merchant_entry is not None
            and best_single_merchant_entry[4] not in seen_alt_hashes
        ):
            _, s_assign, s_pm, s_total, s_hash = best_single_merchant_entry
            seen_alt_hashes.add(s_hash)
            alts.append(
                PlanAlternative(
                    total=s_total,
                    summary=_format_plan_summary(
                        label="Best single-merchant",
                        assignment=s_assign,
                        per_merchant=s_pm,
                        total_demands=total_demands,
                        delta_vs_plan=s_total - plan_total,
                    ),
                )
            )

        for other_idx, (other_hash, (_, o_assign, o_pm, o_total)) in enumerate(ranked_entries):
            if other_hash in seen_alt_hashes:
                continue
            seen_alt_hashes.add(other_hash)
            label = "Optimal plan" if other_idx == 0 and idx > 0 else f"Runner-up #{other_idx + 1}"
            alts.append(
                PlanAlternative(
                    total=o_total,
                    summary=_format_plan_summary(
                        label=label,
                        assignment=o_assign,
                        per_merchant=o_pm,
                        total_demands=total_demands,
                        delta_vs_plan=o_total - plan_total,
                    ),
                )
            )
            if len(alts) >= max(2, cfg.top_k_plans):
                break

        plans.append(
            _assemble_purchase_plan(
                assignment=assignment,
                demands=demands,
                pre_unfulfilled=pre_unfulfilled,
                demand_has_min_order_merchant=demand_has_min_order_merchant,
                shipping_models=shipping_models,
                config=cfg,
                quote_id=resolved_quote_id,
                generated_at=resolved_generated_at,
                base_warnings=base_warnings,
                alternatives=tuple(alts),
            )
        )

    return plans


def optimize_purchase_plan(
    demands: Sequence[Demand],
    matches: Sequence[Match],
    availabilities: Sequence[Availability] | Mapping[tuple[str, str], Availability],
    shipping_models: Mapping[str, MerchantShippingModel],
    *,
    config: OptimizerConfig | None = None,
    quote_id: str | None = None,
    generated_at: datetime | None = None,
    expected_brands: Mapping[str, str] | None = None,
    warnings: Sequence[str] = (),
) -> PurchasePlan:
    """Compute the single best deterministic PurchasePlan (§9)."""
    return optimize_top_k_plans(
        demands=demands,
        matches=matches,
        availabilities=availabilities,
        shipping_models=shipping_models,
        config=config,
        quote_id=quote_id,
        generated_at=generated_at,
        expected_brands=expected_brands,
        warnings=warnings,
    )[0]


def reprice_plan_with_live_shipping(
    plan: PurchasePlan,
    live_quotes: Mapping[str, ShippingQuote] | Sequence[ShippingQuote],
    *,
    config: OptimizerConfig | None = None,
    max_total_tolerance_bps: int | None = None,
) -> PurchasePlan:
    """Re-score a candidate PurchasePlan using live basket ShippingQuotes (§8.5)."""
    if isinstance(live_quotes, Mapping):
        quote_map: dict[str, ShippingQuote] = {
            m_id: live_quotes[m_id] for m_id in sorted(live_quotes)
        }
    else:
        quote_map = {}
        for quote in sorted(
            live_quotes,
            key=lambda q: (q.merchant_id, q.observed_at, q.subtotal, q.fee),
        ):
            quote_map[quote.merchant_id] = quote

    bps = (
        max_total_tolerance_bps
        if max_total_tolerance_bps is not None
        else (config.max_total_tolerance_bps if config is not None else 200)
    )

    repriced_merchants: list[MerchantPlan] = []
    warnings: list[str] = list(plan.warnings)

    for mp in sorted(plan.per_merchant, key=lambda item: item.merchant):
        live_quote = quote_map.get(mp.merchant)
        if live_quote is None:
            warnings.append(
                f"No live shipping quote returned for merchant {mp.merchant!r}; kept estimated fee"
            )
            repriced_merchants.append(mp)
            continue

        new_fee = ensure_money(live_quote.fee, field_name="ShippingQuote.fee")
        new_eta = live_quote.eta_text if live_quote.eta_text is not None else mp.eta
        new_gap = (
            max(0, live_quote.free_over - mp.subtotal)
            if live_quote.free_over is not None
            else 0
        )

        if live_quote.min_order is not None and mp.subtotal < live_quote.min_order:
            warnings.append(
                f"Merchant {mp.merchant!r} subtotal {format_cop(mp.subtotal)} is below live "
                f"min_order {format_cop(live_quote.min_order)}"
            )
        if live_quote.subtotal != mp.subtotal:
            warnings.append(
                f"Merchant {mp.merchant!r} live quote subtotal {format_cop(live_quote.subtotal)} "
                f"differs from planned subtotal {format_cop(mp.subtotal)}"
            )

        repriced_merchants.append(
            MerchantPlan(
                merchant=mp.merchant,
                subtotal=mp.subtotal,
                shipping_fee=new_fee,
                eta=new_eta,
                free_shipping_gap=new_gap,
                items=mp.items,
            )
        )

    per_merchant_tuple = tuple(repriced_merchants)
    new_total = sum_money(mp.subtotal + mp.shipping_fee for mp in per_merchant_tuple)
    new_max_total = compute_max_total(new_total, tolerance_bps=bps)
    new_basket_hash = compute_basket_hash(per_merchant_tuple, currency=plan.currency)

    return PurchasePlan(
        quote_id=plan.quote_id,
        generated_at=plan.generated_at,
        total=new_total,
        basket_hash=new_basket_hash,
        max_total=new_max_total,
        per_merchant=per_merchant_tuple,
        unfulfilled=plan.unfulfilled,
        alternatives=plan.alternatives,
        warnings=tuple(dict.fromkeys(warnings)),
        currency=plan.currency,
    )
