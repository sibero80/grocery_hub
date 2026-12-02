"""Read-only JSON payload builders and authenticated HA HTTP views for WP8 (§15, AC-7)."""

from __future__ import annotations

import asyncio
import importlib
from collections import defaultdict
from collections.abc import Callable, Iterable, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import TYPE_CHECKING, Any, Final, cast

from ..core.money import Money, format_cop
from ..core.ratelimit import (
    DEFAULT_DAILY_CAP,
    MerchantBudgetStatus,
    RateLimiter,
    is_in_refresh_window,
)
from ..core.secrets import REDACTED_PLACEHOLDER, RedactedSecret, redact_text

if TYPE_CHECKING:
    from ..core.store import (
        GroceryStore,
        PriceObservation,
        RateLimitStateRecord,
        SkuMapEntry,
        SkuRecord,
    )

    class _BaseHomeAssistantView:
        """Type-checking stub for Home Assistant's HomeAssistantView."""

        url: str
        name: str
        requires_auth: bool

        def json(self, result: object, status_code: int = 200) -> Any:  # noqa: ANN401
            """Serialize JSON response."""
            ...

        def json_message(self, message: str, status_code: int = 400) -> Any:  # noqa: ANN401
            """Serialize JSON error message response."""
            ...
else:
    try:
        _BaseHomeAssistantView = importlib.import_module(
            "homeassistant.components.http"
        ).HomeAssistantView
        HA_HTTP_AVAILABLE = True
    except ImportError:  # pragma: no cover - plain pytest without Home Assistant installed
        HA_HTTP_AVAILABLE = False

        class _BaseHomeAssistantView:
            """Minimal fallback base class when Home Assistant is not installed."""

            url: str = ""
            name: str = ""
            requires_auth: bool = True

            def json(self, result: object, status_code: int = 200) -> dict[str, Any]:
                """Return plain dict payload in non-HA environments."""
                return {"status_code": status_code, "body": result}

            def json_message(self, message: str, status_code: int = 400) -> dict[str, Any]:
                """Return plain error dict in non-HA environments."""
                return {"status_code": status_code, "body": {"message": message}}


if TYPE_CHECKING:
    HA_HTTP_AVAILABLE = False


DOMAIN: Final[str] = "grocery_hub"
PANEL_STATE_KEY: Final[str] = "panel_state"

type CanaryStatusProvider = Callable[[], Mapping[str, Mapping[str, Any]]]
type ProductNamesProvider = Callable[[], Mapping[int, str]]


class PanelRuntimeState:
    """Mutable runtime container shared across idempotent panel reloads."""

    def __init__(
        self,
        store: GroceryStore,
        *,
        rate_limiter: RateLimiter | None = None,
        canary_status_provider: CanaryStatusProvider | None = None,
        product_names_provider: ProductNamesProvider | None = None,
        extra_secrets: Sequence[str | RedactedSecret] = (),
    ) -> None:
        self.store = store
        self.rate_limiter = rate_limiter
        self.canary_status_provider = canary_status_provider
        self.product_names_provider = product_names_provider
        self.extra_secrets = tuple(extra_secrets)

    def update(
        self,
        store: GroceryStore,
        *,
        rate_limiter: RateLimiter | None = None,
        canary_status_provider: CanaryStatusProvider | None = None,
        product_names_provider: ProductNamesProvider | None = None,
        extra_secrets: Sequence[str | RedactedSecret] = (),
    ) -> None:
        """Refresh active store/providers on config entry reload."""
        self.store = store
        self.rate_limiter = rate_limiter
        self.canary_status_provider = canary_status_provider
        self.product_names_provider = product_names_provider
        if extra_secrets:
            self.extra_secrets = tuple(extra_secrets)


def scrub_payload(
    value: object,
    extra_secrets: Iterable[str | RedactedSecret] = (),
) -> object:
    """Recursively scrub all strings in a JSON-serializable payload via core/secrets.py (INV-3)."""
    secrets_tuple = tuple(extra_secrets)
    return _scrub_recursive(value, secrets_tuple)


def _scrub_mapping(
    value: Mapping[str, object],
    extra_secrets: Iterable[str | RedactedSecret] = (),
) -> dict[str, Any]:
    """Scrub a top-level dictionary payload and preserve dict[str, Any] typing."""
    return cast("dict[str, Any]", scrub_payload(value, extra_secrets))


def _scrub_recursive(value: object, secrets_tuple: tuple[str | RedactedSecret, ...]) -> object:
    if isinstance(value, RedactedSecret):
        return REDACTED_PLACEHOLDER
    if isinstance(value, str):
        return redact_text(value, secrets_tuple)
    if isinstance(value, Mapping):
        return {
            _scrub_recursive(str(k), secrets_tuple): _scrub_recursive(v, secrets_tuple)
            for k, v in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [_scrub_recursive(item, secrets_tuple) for item in value]
    return value


def _fmt_opt_cop(amount: Money | None) -> str | None:
    if amount is None:
        return None
    return format_cop(amount)


def _fmt_iso(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC).isoformat()
    return dt.astimezone(UTC).isoformat()


def _parse_iso_dt(raw: str | None) -> datetime | None:
    if raw is None:
        return None
    cleaned = raw.strip()
    if not cleaned:
        return None
    parsed = datetime.fromisoformat(cleaned)
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _list_all_sku_maps(store: GroceryStore) -> list[SkuMapEntry]:
    """Fetch all active and inactive sku_map rows ordered deterministically."""
    with store._lock:
        conn = store._connect()
        rows = conn.execute(
            """
            SELECT id, grocy_product_id, merchant_id, sku_id,
                   level, confirmed_by, confirmed_at, active
            FROM sku_map
            ORDER BY grocy_product_id ASC, merchant_id ASC, active DESC, id DESC
            """
        ).fetchall()
        return [store._row_to_sku_map(row) for row in rows]


def _list_persisted_rate_limit_states(store: GroceryStore) -> list[RateLimitStateRecord]:
    """Load all persisted rate_limit_state rows when no live RateLimiter is attached."""
    with store._lock:
        conn = store._connect()
        rows = conn.execute(
            "SELECT merchant_id FROM rate_limit_state ORDER BY merchant_id ASC"
        ).fetchall()
    records: list[RateLimitStateRecord] = []
    for row in rows:
        rec = store.get_rate_limit_state(str(row["merchant_id"]))
        if rec is not None:
            records.append(rec)
    return records


def _resolve_product_names(
    store: GroceryStore,
    mappings: Sequence[SkuMapEntry],
    sku_cache: Mapping[int, SkuRecord],
    provided_names: Mapping[int, str] | None,
) -> dict[int, str]:
    """Resolve human-readable names for tracked Grocy products."""
    names: dict[int, str] = {}
    if provided_names:
        for pid, name in provided_names.items():
            if str(name).strip():
                names[int(pid)] = str(name).strip()

    # Check stored quotes for Grocy product names if not explicitly provided
    for quote in store.list_quotes(limit=50):
        for mp in quote.plan.per_merchant:
            for item in mp.items:
                if item.grocy_product_id is not None and item.grocy_product_id not in names:
                    names[item.grocy_product_id] = item.name

    # Fallback to active SKU name, then any SKU name, then Product #<id>
    for mapping in mappings:
        gid = mapping.grocy_product_id
        if gid in names:
            continue
        sku_rec = sku_cache.get(mapping.sku_id)
        if sku_rec is not None and mapping.active:
            names[gid] = sku_rec.name

    for mapping in mappings:
        gid = mapping.grocy_product_id
        if gid in names:
            continue
        sku_rec = sku_cache.get(mapping.sku_id)
        names[gid] = sku_rec.name if sku_rec is not None else f"Product #{gid}"

    return names


def _build_sku_cache(store: GroceryStore) -> dict[int, SkuRecord]:
    return {sku.id: sku for sku in store.list_skus()}


def _round_decimal_int(val: Decimal) -> int:
    return int(val.quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def _compute_unit_price_stats(
    history: Sequence[PriceObservation],
    *,
    now: datetime | None,
    window_days: int,
) -> dict[str, Any] | None:
    """Compute summary stats for unit_price_norm observations."""
    norm_obs = [obs for obs in history if obs.unit_price_norm is not None]
    if not norm_obs:
        return None

    values = [int(obs.unit_price_norm) for obs in norm_obs if obs.unit_price_norm is not None]
    min_u = min(values)
    max_u = max(values)
    avg_u = _round_decimal_int(Decimal(sum(values)) / Decimal(len(values)))
    latest_u = values[-1]
    norm_unit = norm_obs[-1].norm_unit

    ref_now = now if now is not None else norm_obs[-1].ts
    if ref_now.tzinfo is None:
        ref_now = ref_now.replace(tzinfo=UTC)

    cutoff = ref_now - timedelta(days=window_days)
    win_vals = sorted(
        int(obs.unit_price_norm)
        for obs in norm_obs
        if obs.unit_price_norm is not None and obs.ts >= cutoff
    )
    median_u: int | None = None
    if win_vals:
        mid = len(win_vals) // 2
        if len(win_vals) % 2 == 1:
            median_u = win_vals[mid]
        else:
            median_u = _round_decimal_int(
                Decimal(win_vals[mid - 1] + win_vals[mid]) / Decimal(2)
            )

    return {
        "norm_unit": norm_unit,
        "unit_price_min": min_u,
        "unit_price_min_formatted": format_cop(min_u),
        "unit_price_max": max_u,
        "unit_price_max_formatted": format_cop(max_u),
        "unit_price_avg": avg_u,
        "unit_price_avg_formatted": format_cop(avg_u),
        "unit_price_latest": latest_u,
        "unit_price_latest_formatted": format_cop(latest_u),
        "unit_price_median_90d": median_u,
        "unit_price_median_90d_formatted": _fmt_opt_cop(median_u),
    }


def build_products_payload(
    store: GroceryStore,
    *,
    product_names: Mapping[int, str] | None = None,
    extra_secrets: Iterable[str | RedactedSecret] = (),
) -> dict[str, Any]:
    """Build payload for GET /api/grocery_hub/products."""
    mappings = _list_all_sku_maps(store)
    sku_cache = _build_sku_cache(store)
    resolved_names = _resolve_product_names(store, mappings, sku_cache, product_names)

    by_product: dict[int, list[SkuMapEntry]] = defaultdict(list)
    for m in mappings:
        by_product[m.grocy_product_id].append(m)

    active_pairs = {
        (m.grocy_product_id, m.merchant_id) for m in mappings if m.active
    }

    products_out: list[dict[str, Any]] = []
    for gid in sorted(by_product):
        p_maps = by_product[gid]
        sku_items: list[dict[str, Any]] = []
        active_prices: list[int] = []
        unit_candidates: list[tuple[int, str | None]] = []
        merchants_seen: set[str] = set()
        active_count = 0
        pending_count = 0

        for m in p_maps:
            sku_rec = sku_cache.get(m.sku_id)
            latest_obs = store.get_latest_price_obs(m.sku_id)
            is_pending = (not m.active) and ((gid, m.merchant_id) not in active_pairs)
            if m.active:
                active_count += 1
                merchants_seen.add(m.merchant_id)
            elif is_pending:
                pending_count += 1

            if (
                m.active
                and latest_obs is not None
                and latest_obs.available
                and latest_obs.deliverable
            ):
                active_prices.append(latest_obs.price)
                if latest_obs.unit_price_norm is not None:
                    unit_candidates.append((latest_obs.unit_price_norm, latest_obs.norm_unit))

            sku_items.append(
                {
                    "map_id": m.id,
                    "sku_id": m.sku_id,
                    "merchant_id": m.merchant_id,
                    "sku": sku_rec.sku if sku_rec is not None else str(m.sku_id),
                    "name": sku_rec.name if sku_rec is not None else f"SKU #{m.sku_id}",
                    "brand": sku_rec.brand if sku_rec is not None else None,
                    "ean": sku_rec.ean if sku_rec is not None else None,
                    "pack_qty": sku_rec.pack_qty if sku_rec is not None else None,
                    "pack_unit": sku_rec.pack_unit if sku_rec is not None else None,
                    "level": m.level,
                    "confirmed_by": m.confirmed_by,
                    "confirmed_at": _fmt_iso(m.confirmed_at),
                    "active": m.active,
                    "pending": is_pending,
                    "latest_price": latest_obs.price if latest_obs is not None else None,
                    "latest_price_formatted": (
                        format_cop(latest_obs.price) if latest_obs is not None else None
                    ),
                    "latest_unit_price_norm": (
                        latest_obs.unit_price_norm if latest_obs is not None else None
                    ),
                    "latest_unit_price_norm_formatted": (
                        _fmt_opt_cop(latest_obs.unit_price_norm)
                        if latest_obs is not None
                        else None
                    ),
                    "norm_unit": latest_obs.norm_unit if latest_obs is not None else None,
                    "promo": latest_obs.promo if latest_obs is not None else False,
                    "available": latest_obs.available if latest_obs is not None else None,
                    "deliverable": latest_obs.deliverable if latest_obs is not None else None,
                    "latest_ts": _fmt_iso(latest_obs.ts) if latest_obs is not None else None,
                }
            )

        min_price = min(active_prices) if active_prices else None
        best_unit, best_norm_unit = (
            min(unit_candidates, key=lambda item: item[0])
            if unit_candidates
            else (None, None)
        )

        products_out.append(
            {
                "grocy_product_id": gid,
                "name": resolved_names.get(gid, f"Product #{gid}"),
                "merchants": sorted(merchants_seen),
                "mapped_sku_count": len(sku_items),
                "active_sku_count": active_count,
                "pending_sku_count": pending_count,
                "latest_min_price": min_price,
                "latest_min_price_formatted": _fmt_opt_cop(min_price),
                "best_unit_price_norm": best_unit,
                "best_unit_price_norm_formatted": _fmt_opt_cop(best_unit),
                "norm_unit": best_norm_unit,
                "skus": sku_items,
            }
        )

    payload = {
        "products": products_out,
        "total_products": len(products_out),
        "merchants": [m.to_dict() for m in store.list_merchants()],
    }
    return _scrub_mapping(payload, extra_secrets)


def build_product_history_payload(
    store: GroceryStore,
    grocy_product_id: int,
    *,
    since: datetime | None = None,
    until: datetime | None = None,
    now: datetime | None = None,
    window_days: int = 90,
    include_inactive: bool = False,
    product_names: Mapping[int, str] | None = None,
    extra_secrets: Iterable[str | RedactedSecret] = (),
) -> dict[str, Any]:
    """Build payload for GET /api/grocery_hub/products/{grocy_product_id}/history (AC-7)."""
    all_mappings = store.get_sku_maps_for_product(
        grocy_product_id,
        active_only=not include_inactive,
    )
    sku_cache = _build_sku_cache(store)
    resolved_names = _resolve_product_names(store, all_mappings, sku_cache, product_names)

    series_out: list[dict[str, Any]] = []
    total_obs = 0
    promo_obs = 0
    gap_obs = 0
    lowest_latest_prices: list[int] = []
    lowest_latest_units: list[tuple[int, str | None]] = []

    for mapping in all_mappings:
        sku_rec = sku_cache.get(mapping.sku_id) or store.get_sku(mapping.sku_id)
        if sku_rec is None:
            continue

        history = store.get_price_history(mapping.sku_id, since=since, until=until)
        stats = store.get_price_stats(mapping.sku_id, now=now, window_days=window_days)
        unit_stats = _compute_unit_price_stats(history, now=now, window_days=window_days)

        points: list[dict[str, Any]] = []
        norm_unit_seen: str | None = None
        for obs in history:
            is_gap = not (obs.available and obs.deliverable)
            if obs.promo:
                promo_obs += 1
            if is_gap:
                gap_obs += 1
            if obs.norm_unit is not None:
                norm_unit_seen = obs.norm_unit
            points.append(
                {
                    "ts": _fmt_iso(obs.ts),
                    "price": obs.price,
                    "price_formatted": format_cop(obs.price),
                    "list_price": obs.list_price,
                    "list_price_formatted": _fmt_opt_cop(obs.list_price),
                    "promo": obs.promo,
                    "unit_price_norm": obs.unit_price_norm,
                    "unit_price_norm_formatted": _fmt_opt_cop(obs.unit_price_norm),
                    "norm_unit": obs.norm_unit,
                    "available": obs.available,
                    "deliverable": obs.deliverable,
                    "availability_gap": is_gap,
                    "source": obs.source,
                }
            )

        total_obs += len(points)
        if history:
            latest_obs = history[-1]
            if latest_obs.available and latest_obs.deliverable:
                lowest_latest_prices.append(latest_obs.price)
                if latest_obs.unit_price_norm is not None:
                    lowest_latest_units.append(
                        (latest_obs.unit_price_norm, latest_obs.norm_unit)
                    )

        stats_dict: dict[str, Any] | None = None
        if stats is not None:
            delta = (
                stats.latest_price - stats.previous_price
                if stats.previous_price is not None
                else None
            )
            stats_dict = {
                "count": stats.count,
                "min_price": stats.min_price,
                "min_price_formatted": format_cop(stats.min_price),
                "max_price": stats.max_price,
                "max_price_formatted": format_cop(stats.max_price),
                "avg_price": stats.avg_price,
                "avg_price_formatted": format_cop(stats.avg_price),
                "median_90d": stats.median_90d,
                "median_90d_formatted": _fmt_opt_cop(stats.median_90d),
                "latest_price": stats.latest_price,
                "latest_price_formatted": format_cop(stats.latest_price),
                "previous_price": stats.previous_price,
                "previous_price_formatted": _fmt_opt_cop(stats.previous_price),
                "last_change_delta": delta,
                "last_change_delta_formatted": _fmt_opt_cop(delta),
                "latest_ts": _fmt_iso(stats.latest_ts),
                "last_change_at": _fmt_iso(stats.last_change_at),
                "pct_vs_median_90d": stats.pct_vs_median_90d,
            }
            if unit_stats is not None:
                stats_dict.update(unit_stats)

        series_out.append(
            {
                "sku_id": sku_rec.id,
                "merchant_id": sku_rec.merchant_id,
                "sku": sku_rec.sku,
                "name": sku_rec.name,
                "brand": sku_rec.brand,
                "ean": sku_rec.ean,
                "pack_qty": sku_rec.pack_qty,
                "pack_unit": sku_rec.pack_unit,
                "norm_unit": norm_unit_seen,
                "match_level": mapping.level,
                "confirmed_by": mapping.confirmed_by,
                "active": mapping.active,
                "series": points,
                "stats": stats_dict,
            }
        )

    best_latest_unit, best_latest_norm_unit = (
        min(lowest_latest_units, key=lambda x: x[0])
        if lowest_latest_units
        else (None, None)
    )
    lowest_latest_price = min(lowest_latest_prices) if lowest_latest_prices else None

    payload = {
        "grocy_product_id": grocy_product_id,
        "product_name": resolved_names.get(grocy_product_id, f"Product #{grocy_product_id}"),
        "window_days": window_days,
        "series": series_out,
        "summary": {
            "sku_count": len(series_out),
            "total_observations": total_obs,
            "promo_observations": promo_obs,
            "availability_gap_count": gap_obs,
            "lowest_latest_price": lowest_latest_price,
            "lowest_latest_price_formatted": _fmt_opt_cop(lowest_latest_price),
            "lowest_latest_unit_price_norm": best_latest_unit,
            "lowest_latest_unit_price_norm_formatted": _fmt_opt_cop(best_latest_unit),
            "norm_unit": best_latest_norm_unit,
        },
    }
    return _scrub_mapping(payload, extra_secrets)


def build_product_comparison_payload(
    store: GroceryStore,
    grocy_product_id: int,
    *,
    now: datetime | None = None,
    window_days: int = 90,
    product_names: Mapping[int, str] | None = None,
    extra_secrets: Iterable[str | RedactedSecret] = (),
) -> dict[str, Any]:
    """Build payload for GET /api/grocery_hub/products/{grocy_product_id}/comparison."""
    entries = store.get_product_price_comparison(grocy_product_id)
    mappings = store.get_sku_maps_for_product(grocy_product_id, active_only=True)
    sku_cache = _build_sku_cache(store)
    resolved_names = _resolve_product_names(store, mappings, sku_cache, product_names)

    raw_rows: list[dict[str, Any]] = []
    deliverable_unit_prices: list[int] = []
    deliverable_prices: list[int] = []

    for entry in entries:
        sku_rec = sku_cache.get(entry.sku_id) or store.get_sku(entry.sku_id)
        obs = entry.latest_obs
        stats = store.get_price_stats(entry.sku_id, now=now, window_days=window_days)

        price = obs.price if obs is not None else None
        unit_price = (
            obs.unit_price_norm
            if obs is not None and obs.unit_price_norm is not None
            else price
        )
        available = obs.available if obs is not None else False
        deliverable = obs.deliverable if obs is not None else False

        if obs is not None and available and deliverable:
            deliverable_prices.append(obs.price)
            if unit_price is not None:
                deliverable_unit_prices.append(unit_price)

        raw_rows.append(
            {
                "merchant_id": entry.merchant_id,
                "sku_id": entry.sku_id,
                "sku": entry.sku,
                "name": entry.name,
                "brand": entry.brand,
                "ean": sku_rec.ean if sku_rec is not None else None,
                "pack_qty": sku_rec.pack_qty if sku_rec is not None else None,
                "pack_unit": sku_rec.pack_unit if sku_rec is not None else None,
                "match_level": entry.match_level,
                "confirmed_by": entry.confirmed_by,
                "price": price,
                "price_formatted": _fmt_opt_cop(price),
                "list_price": obs.list_price if obs is not None else None,
                "list_price_formatted": (
                    _fmt_opt_cop(obs.list_price) if obs is not None else None
                ),
                "unit_price_norm": obs.unit_price_norm if obs is not None else None,
                "unit_price_norm_formatted": (
                    _fmt_opt_cop(obs.unit_price_norm) if obs is not None else None
                ),
                "effective_unit_price": unit_price,
                "norm_unit": obs.norm_unit if obs is not None else None,
                "promo": obs.promo if obs is not None else False,
                "available": available,
                "deliverable": deliverable,
                "source": obs.source if obs is not None else None,
                "observed_at": _fmt_iso(obs.ts) if obs is not None else None,
                "median_90d": stats.median_90d if stats is not None else None,
                "median_90d_formatted": (
                    _fmt_opt_cop(stats.median_90d) if stats is not None else None
                ),
                "pct_vs_median_90d": stats.pct_vs_median_90d if stats is not None else None,
            }
        )

    best_unit = min(deliverable_unit_prices) if deliverable_unit_prices else None
    best_price = min(deliverable_prices) if deliverable_prices else None

    for row in raw_rows:
        eff_unit = row.pop("effective_unit_price")
        is_deliv = bool(row["available"] and row["deliverable"])
        row["is_best_unit_price"] = (
            is_deliv and best_unit is not None and eff_unit == best_unit
        )
        row["is_best_price"] = (
            is_deliv and best_price is not None and row["price"] == best_price
        )
        if is_deliv and best_unit and eff_unit is not None and best_unit > 0:
            row["pct_above_best_unit_price"] = round(
                ((eff_unit - best_unit) / best_unit) * 100.0, 2
            )
        else:
            row["pct_above_best_unit_price"] = None

    raw_rows.sort(
        key=lambda r: (
            not (r["available"] and r["deliverable"]),
            r["unit_price_norm"]
            if r["unit_price_norm"] is not None
            else (r["price"] if r["price"] is not None else 10**15),
            r["price"] if r["price"] is not None else 10**15,
            str(r["merchant_id"]),
        )
    )

    payload = {
        "grocy_product_id": grocy_product_id,
        "product_name": resolved_names.get(grocy_product_id, f"Product #{grocy_product_id}"),
        "best_unit_price_norm": best_unit,
        "best_unit_price_norm_formatted": _fmt_opt_cop(best_unit),
        "best_price": best_price,
        "best_price_formatted": _fmt_opt_cop(best_price),
        "entries": raw_rows,
    }
    return _scrub_mapping(payload, extra_secrets)


def _estimate_best_single_merchant(
    store: GroceryStore,
    plan_items: list[tuple[str, Any]],
    plan_shipping_by_merchant: Mapping[str, tuple[int, int, int]],
    all_sku_maps: Sequence[SkuMapEntry],
) -> dict[str, Any] | None:
    """Compute the cheapest single-merchant basket covering every fulfilled plan item."""
    if not plan_items:
        return None

    candidate_merchants: set[str] = {m.id for m in store.list_merchants()}
    candidate_merchants.update(m.merchant_id for m in all_sku_maps if m.active)
    candidate_merchants.update(merchant for merchant, _item in plan_items)

    # Index active sku_map by (grocy_product_id, merchant_id) -> sku_id
    map_index: dict[tuple[int, str], int] = {
        (m.grocy_product_id, m.merchant_id): m.sku_id
        for m in all_sku_maps
        if m.active
    }

    best: dict[str, Any] | None = None
    for merchant_id in sorted(candidate_merchants):
        subtotal = 0
        covered_all = True
        for item_merchant, item in plan_items:
            if item_merchant == merchant_id:
                subtotal += int(item.line_total)
                continue
            if item.grocy_product_id is None:
                covered_all = False
                break
            mapped_sku_id = map_index.get((int(item.grocy_product_id), merchant_id))
            if mapped_sku_id is None:
                covered_all = False
                break
            obs = store.get_latest_price_obs(mapped_sku_id)
            if obs is None or not (obs.available and obs.deliverable):
                covered_all = False
                break
            subtotal += obs.price * int(item.qty)

        if not covered_all:
            continue

        shipping_fee = 0
        shipping_obs = store.get_shipping_history(merchant_id, limit=1)
        if shipping_obs:
            latest_sq = shipping_obs[0]
            if latest_sq.min_order is not None and subtotal < latest_sq.min_order:
                continue
            if latest_sq.free_over is not None and subtotal >= latest_sq.free_over:
                shipping_fee = 0
            else:
                shipping_fee = latest_sq.fee
        elif merchant_id in plan_shipping_by_merchant:
            plan_sub, plan_fee, free_gap = plan_shipping_by_merchant[merchant_id]
            shipping_fee = (
                0 if free_gap > 0 and subtotal >= plan_sub + free_gap else plan_fee
            )

        total = subtotal + shipping_fee
        if best is None or total < best["total"]:
            best = {
                "merchant_id": merchant_id,
                "subtotal": subtotal,
                "subtotal_formatted": format_cop(subtotal),
                "shipping_fee": shipping_fee,
                "shipping_fee_formatted": format_cop(shipping_fee),
                "total": total,
                "total_formatted": format_cop(total),
            }

    return best


def build_quotes_payload(
    store: GroceryStore,
    *,
    limit: int = 50,
    extra_secrets: Iterable[str | RedactedSecret] = (),
) -> dict[str, Any]:
    """Build payload for GET /api/grocery_hub/quotes with computed savings."""
    quotes = store.list_quotes(limit=limit)
    all_sku_maps = _list_all_sku_maps(store)

    quotes_out: list[dict[str, Any]] = []
    for rec in quotes:
        plan = rec.plan
        plan_items: list[tuple[str, Any]] = []
        plan_shipping: dict[str, tuple[int, int, int]] = {}
        per_merchant_out: list[dict[str, Any]] = []

        for mp in plan.per_merchant:
            plan_shipping[mp.merchant] = (mp.subtotal, mp.shipping_fee, mp.free_shipping_gap)
            items_out: list[dict[str, Any]] = []
            for item in mp.items:
                plan_items.append((mp.merchant, item))
                item_dict = item.to_dict()
                item_dict["unit_price_formatted"] = format_cop(item.unit_price)
                item_dict["unit_price_norm_formatted"] = _fmt_opt_cop(item.unit_price_norm)
                item_dict["line_total_formatted"] = format_cop(item.line_total)
                items_out.append(item_dict)

            per_merchant_out.append(
                {
                    "merchant": mp.merchant,
                    "subtotal": mp.subtotal,
                    "subtotal_formatted": format_cop(mp.subtotal),
                    "shipping_fee": mp.shipping_fee,
                    "shipping_fee_formatted": format_cop(mp.shipping_fee),
                    "eta": mp.eta,
                    "free_shipping_gap": mp.free_shipping_gap,
                    "free_shipping_gap_formatted": format_cop(mp.free_shipping_gap),
                    "items": items_out,
                }
            )

        best_single = _estimate_best_single_merchant(
            store, plan_items, plan_shipping, all_sku_maps
        )
        savings: int | None = None
        savings_pct: float | None = None
        if best_single is not None:
            savings = int(best_single["total"]) - plan.total
            if int(best_single["total"]) > 0:
                savings_pct = round((savings / int(best_single["total"])) * 100.0, 2)

        quotes_out.append(
            {
                "id": rec.id,
                "created_at": _fmt_iso(rec.created_at),
                "status": rec.status,
                "currency": plan.currency,
                "total": plan.total,
                "total_formatted": format_cop(plan.total),
                "max_total": plan.max_total,
                "max_total_formatted": format_cop(plan.max_total),
                "basket_hash": plan.basket_hash,
                "merchant_count": len(plan.per_merchant),
                "item_count": len(plan_items),
                "per_merchant": per_merchant_out,
                "unfulfilled": [u.to_dict() for u in plan.unfulfilled],
                "alternatives": [
                    {
                        "total": a.total,
                        "total_formatted": format_cop(a.total),
                        "summary": a.summary,
                    }
                    for a in plan.alternatives
                ],
                "warnings": list(plan.warnings),
                "best_single_merchant": best_single,
                "savings": savings,
                "savings_formatted": _fmt_opt_cop(savings),
                "savings_pct": savings_pct,
            }
        )

    payload = {
        "quotes": quotes_out,
        "total_quotes": len(quotes_out),
    }
    return _scrub_mapping(payload, extra_secrets)


def build_mappings_payload(
    store: GroceryStore,
    *,
    status_filter: str = "all",
    product_names: Mapping[int, str] | None = None,
    extra_secrets: Iterable[str | RedactedSecret] = (),
) -> dict[str, Any]:
    """Build payload for GET /api/grocery_hub/mappings (active & pending sku_map entries)."""
    mappings = _list_all_sku_maps(store)
    sku_cache = _build_sku_cache(store)
    resolved_names = _resolve_product_names(store, mappings, sku_cache, product_names)
    active_pairs = {
        (m.grocy_product_id, m.merchant_id) for m in mappings if m.active
    }

    all_entries: list[dict[str, Any]] = []
    active_count = 0
    pending_count = 0
    inactive_count = 0

    for m in mappings:
        sku_rec = sku_cache.get(m.sku_id)
        latest_obs = store.get_latest_price_obs(m.sku_id)
        if m.active:
            review_status = "active"
            active_count += 1
        elif (m.grocy_product_id, m.merchant_id) not in active_pairs:
            review_status = "pending"
            pending_count += 1
        else:
            review_status = "inactive"
            inactive_count += 1

        all_entries.append(
            {
                "id": m.id,
                "grocy_product_id": m.grocy_product_id,
                "product_name": resolved_names.get(
                    m.grocy_product_id, f"Product #{m.grocy_product_id}"
                ),
                "merchant_id": m.merchant_id,
                "sku_id": m.sku_id,
                "sku": sku_rec.sku if sku_rec is not None else str(m.sku_id),
                "sku_name": sku_rec.name if sku_rec is not None else f"SKU #{m.sku_id}",
                "brand": sku_rec.brand if sku_rec is not None else None,
                "ean": sku_rec.ean if sku_rec is not None else None,
                "level": m.level,
                "confirmed_by": m.confirmed_by,
                "confirmed_at": _fmt_iso(m.confirmed_at),
                "active": m.active,
                "pending": review_status == "pending",
                "review_status": review_status,
                "latest_price": latest_obs.price if latest_obs is not None else None,
                "latest_price_formatted": (
                    _fmt_opt_cop(latest_obs.price) if latest_obs is not None else None
                ),
                "resolve_service": "grocery_hub.resolve_mapping",
            }
        )

    normalized_filter = status_filter.strip().lower()
    if normalized_filter in {"active", "pending", "inactive"}:
        filtered = [e for e in all_entries if e["review_status"] == normalized_filter]
    else:
        filtered = all_entries

    payload = {
        "mappings": filtered,
        "total_count": len(all_entries),
        "active_count": active_count,
        "pending_count": pending_count,
        "inactive_count": inactive_count,
        "resolve_service": "grocery_hub.resolve_mapping",
    }
    return _scrub_mapping(payload, extra_secrets)


def _normalize_canary_entry(raw: Mapping[str, Any] | None) -> dict[str, Any]:
    if not raw:
        return {
            "ok": None,
            "status": "unknown",
            "checked_at": None,
            "error": None,
            "capabilities": None,
        }
    ok_raw = raw.get("ok")
    ok_val: bool | None = bool(ok_raw) if ok_raw is not None else None
    status_raw = raw.get("status")
    if status_raw is not None:
        status_str = str(status_raw)
    elif ok_val is True:
        status_str = "ok"
    elif ok_val is False:
        status_str = "drift"
    else:
        status_str = "unknown"

    checked_raw = raw.get("checked_at")
    if isinstance(checked_raw, datetime):
        checked_at = _fmt_iso(checked_raw)
    elif checked_raw is not None:
        checked_at = str(checked_raw)
    else:
        checked_at = None

    err_raw = raw.get("error")
    caps_raw = raw.get("capabilities")
    caps_dict = dict(caps_raw) if isinstance(caps_raw, Mapping) else None

    return {
        "ok": ok_val,
        "status": status_str,
        "checked_at": checked_at,
        "error": str(err_raw) if err_raw is not None else None,
        "capabilities": caps_dict,
    }


def build_health_payload(
    store: GroceryStore,
    *,
    rate_limiter: RateLimiter | None = None,
    canary_statuses: Mapping[str, Mapping[str, Any]] | None = None,
    now: datetime | None = None,
    extra_secrets: Iterable[str | RedactedSecret] = (),
) -> dict[str, Any]:
    """Build payload for GET /api/grocery_hub/health."""
    ref_now = now if now is not None else datetime.now(tz=UTC)
    if ref_now.tzinfo is None:
        ref_now = ref_now.replace(tzinfo=UTC)

    merchants_by_id = {m.id: m for m in store.list_merchants()}
    live_statuses: dict[str, MerchantBudgetStatus] = (
        rate_limiter.get_all_budget_statuses() if rate_limiter is not None else {}
    )
    persisted_records = {
        rec.merchant_id: rec for rec in _list_persisted_rate_limit_states(store)
    }
    canary_map = dict(canary_statuses) if canary_statuses else {}

    all_ids = sorted(
        set(merchants_by_id)
        | set(live_statuses)
        | set(persisted_records)
        | set(canary_map)
    )

    merchants_out: list[dict[str, Any]] = []
    open_circuits = 0
    healthy_canaries = 0
    drifted_canaries = 0

    for merchant_id in all_ids:
        merchant_rec = merchants_by_id.get(merchant_id)
        status_obj = (
            rate_limiter.get_merchant_budget_status(merchant_id)
            if rate_limiter is not None
            else None
        )
        persisted = persisted_records.get(merchant_id)

        if status_obj is not None:
            daily_count = status_obj.daily_count
            daily_cap = status_obj.daily_cap
            daily_remaining = status_obj.daily_remaining
            window_date = status_obj.window_date
            consecutive_failures = status_obj.consecutive_failures
            circuit_state = status_obj.circuit_state
            circuit_open_until = _fmt_iso(status_obj.circuit_open_until)
            backoff_until = _fmt_iso(status_obj.backoff_until)
            last_success_at = _fmt_iso(status_obj.last_success_at)
            last_failure_at = _fmt_iso(status_obj.last_failure_at)
            last_error = status_obj.last_error
            in_refresh = status_obj.in_refresh_window
        elif persisted is not None:
            daily_count = persisted.daily_count
            daily_cap = DEFAULT_DAILY_CAP
            daily_remaining = max(0, daily_cap - daily_count)
            window_date = persisted.window_date
            consecutive_failures = persisted.consecutive_failures
            if persisted.circuit_open_until is not None:
                circuit_state = (
                    "open" if ref_now < persisted.circuit_open_until else "half_open"
                )
            else:
                circuit_state = "closed"
            circuit_open_until = (
                _fmt_iso(persisted.circuit_open_until)
                if circuit_state == "open"
                else None
            )
            backoff_until = (
                _fmt_iso(persisted.backoff_until)
                if persisted.backoff_until is not None and ref_now < persisted.backoff_until
                else None
            )
            last_success_at = _fmt_iso(persisted.last_success_at)
            last_failure_at = _fmt_iso(persisted.last_failure_at)
            last_error = persisted.last_error
            in_refresh = is_in_refresh_window(ref_now)
        else:
            daily_count = 0
            daily_cap = DEFAULT_DAILY_CAP
            daily_remaining = DEFAULT_DAILY_CAP
            window_date = ref_now.date().isoformat()
            consecutive_failures = 0
            circuit_state = "closed"
            circuit_open_until = None
            backoff_until = None
            last_success_at = None
            last_failure_at = None
            last_error = None
            in_refresh = is_in_refresh_window(ref_now)

        if circuit_state == "open":
            open_circuits += 1

        canary_norm = _normalize_canary_entry(canary_map.get(merchant_id))
        if canary_norm["ok"] is True:
            healthy_canaries += 1
        elif canary_norm["ok"] is False:
            drifted_canaries += 1

        budget_used_pct = (
            round((daily_count / daily_cap) * 100.0, 2) if daily_cap > 0 else 0.0
        )

        merchants_out.append(
            {
                "merchant_id": merchant_id,
                "name": merchant_rec.name if merchant_rec is not None else merchant_id,
                "kind": merchant_rec.kind if merchant_rec is not None else None,
                "enabled": merchant_rec.enabled if merchant_rec is not None else True,
                "daily_count": daily_count,
                "daily_cap": daily_cap,
                "daily_remaining": daily_remaining,
                "budget_used_pct": budget_used_pct,
                "window_date": window_date,
                "consecutive_failures": consecutive_failures,
                "circuit_state": circuit_state,
                "circuit_open_until": circuit_open_until,
                "backoff_until": backoff_until,
                "last_success_at": last_success_at,
                "last_failure_at": last_failure_at,
                "last_error": last_error,
                "in_refresh_window": in_refresh,
                "canary": canary_norm,
            }
        )

    audit_entries = [
        {
            "id": entry.id,
            "ts": _fmt_iso(entry.ts),
            "actor": entry.actor,
            "action": entry.action,
            "detail_scrubbed": entry.detail_scrubbed,
        }
        for entry in store.list_audit_log(limit=20)
    ]

    payload = {
        "merchants": merchants_out,
        "summary": {
            "total_merchants": len(merchants_out),
            "open_circuits": open_circuits,
            "healthy_canaries": healthy_canaries,
            "drifted_canaries": drifted_canaries,
            "in_refresh_window": is_in_refresh_window(ref_now),
        },
        "audit_log": audit_entries,
    }
    return _scrub_mapping(payload, extra_secrets)


class _BaseGroceryHubView(_BaseHomeAssistantView):
    """Authenticated read-only base view offloading SQLite work from the event loop."""

    requires_auth = True

    def __init__(self, state_getter: Callable[[], PanelRuntimeState]) -> None:
        self._state_getter = state_getter

    async def _run_sync(
        self,
        request: Any,  # noqa: ANN401
        func: Callable[[PanelRuntimeState], dict[str, Any]],
    ) -> Any:  # noqa: ANN401
        state = self._state_getter()
        hass = getattr(request, "app", {}).get("hass") if hasattr(request, "app") else None
        if hass is not None and hasattr(hass, "async_add_executor_job"):
            payload = await hass.async_add_executor_job(func, state)
        else:
            payload = await asyncio.to_thread(func, state)
        return self.json(payload)

    @staticmethod
    def _get_product_names(state: PanelRuntimeState) -> Mapping[int, str] | None:
        if state.product_names_provider is None:
            return None
        return state.product_names_provider()


class ProductsView(_BaseGroceryHubView):
    """GET /api/grocery_hub/products."""

    url = "/api/grocery_hub/products"
    name = "api:grocery_hub:products"

    async def get(self, request: Any) -> Any:  # noqa: ANN401
        """Return tracked Grocy products and mapped merchant SKUs."""
        return await self._run_sync(
            request,
            lambda st: build_products_payload(
                st.store,
                product_names=self._get_product_names(st),
                extra_secrets=st.extra_secrets,
            ),
        )


class ProductHistoryView(_BaseGroceryHubView):
    """GET /api/grocery_hub/products/{grocy_product_id}/history."""

    url = "/api/grocery_hub/products/{grocy_product_id}/history"
    name = "api:grocery_hub:product_history"

    async def get(self, request: Any, grocy_product_id: str) -> Any:  # noqa: ANN401
        """Return price & normalized unit-price series and stats for a Grocy product."""
        try:
            pid = int(grocy_product_id)
        except ValueError:
            return self.json_message("Invalid grocy_product_id", status_code=400)

        query = getattr(request, "query", {})
        try:
            since = _parse_iso_dt(query.get("since"))
            until = _parse_iso_dt(query.get("until"))
        except ValueError:
            return self.json_message("Invalid since/until timestamp", status_code=400)

        include_inactive = str(query.get("include_inactive", "")).lower() in {
            "1",
            "true",
            "yes",
        }
        return await self._run_sync(
            request,
            lambda st: build_product_history_payload(
                st.store,
                pid,
                since=since,
                until=until,
                include_inactive=include_inactive,
                product_names=self._get_product_names(st),
                extra_secrets=st.extra_secrets,
            ),
        )


class ProductComparisonView(_BaseGroceryHubView):
    """GET /api/grocery_hub/products/{grocy_product_id}/comparison."""

    url = "/api/grocery_hub/products/{grocy_product_id}/comparison"
    name = "api:grocery_hub:product_comparison"

    async def get(self, request: Any, grocy_product_id: str) -> Any:  # noqa: ANN401
        """Return unit-price normalized merchant comparison for a Grocy product."""
        try:
            pid = int(grocy_product_id)
        except ValueError:
            return self.json_message("Invalid grocy_product_id", status_code=400)

        return await self._run_sync(
            request,
            lambda st: build_product_comparison_payload(
                st.store,
                pid,
                product_names=self._get_product_names(st),
                extra_secrets=st.extra_secrets,
            ),
        )


class QuotesView(_BaseGroceryHubView):
    """GET /api/grocery_hub/quotes."""

    url = "/api/grocery_hub/quotes"
    name = "api:grocery_hub:quotes"

    async def get(self, request: Any) -> Any:  # noqa: ANN401
        """Return quote history with totals and savings vs best single-merchant basket."""
        query = getattr(request, "query", {})
        raw_limit = query.get("limit", "50")
        try:
            limit = max(1, min(200, int(raw_limit)))
        except ValueError:
            return self.json_message("Invalid limit parameter", status_code=400)

        return await self._run_sync(
            request,
            lambda st: build_quotes_payload(
                st.store,
                limit=limit,
                extra_secrets=st.extra_secrets,
            ),
        )


class MappingsView(_BaseGroceryHubView):
    """GET /api/grocery_hub/mappings."""

    url = "/api/grocery_hub/mappings"
    name = "api:grocery_hub:mappings"

    async def get(self, request: Any) -> Any:  # noqa: ANN401
        """Return active & pending sku_map entries with review metadata."""
        query = getattr(request, "query", {})
        status_filter = str(query.get("status", "all"))
        return await self._run_sync(
            request,
            lambda st: build_mappings_payload(
                st.store,
                status_filter=status_filter,
                product_names=self._get_product_names(st),
                extra_secrets=st.extra_secrets,
            ),
        )


class HealthView(_BaseGroceryHubView):
    """GET /api/grocery_hub/health."""

    url = "/api/grocery_hub/health"
    name = "api:grocery_hub:health"

    async def get(self, request: Any) -> Any:  # noqa: ANN401
        """Return per-merchant rate-limiter, daily-budget, circuit-breaker, and canary status."""

        def _build(st: PanelRuntimeState) -> dict[str, Any]:
            canaries = (
                st.canary_status_provider()
                if st.canary_status_provider is not None
                else None
            )
            return build_health_payload(
                st.store,
                rate_limiter=st.rate_limiter,
                canary_statuses=canaries,
                extra_secrets=st.extra_secrets,
            )

        return await self._run_sync(request, _build)


def build_panel_views(
    state_getter: Callable[[], PanelRuntimeState],
) -> tuple[_BaseGroceryHubView, ...]:
    """Instantiate all six read-only authenticated HTTP API views."""
    return (
        ProductsView(state_getter),
        ProductHistoryView(state_getter),
        ProductComparisonView(state_getter),
        QuotesView(state_getter),
        MappingsView(state_getter),
        HealthView(state_getter),
    )
