"""SQLite persistence layer and async wrappers for Grocery Hub (§5.2, NFR-3)."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from threading import RLock
from typing import TYPE_CHECKING, Any, Final

from .models import (
    Availability,
    CartItem,
    CartPolicyChoice,
    CartSnapshot,
    MatchLevel,
    Merchant,
    MerchantKind,
    NormUnit,
    Offer,
    Order,
    OrderLine,
    PlanApproval,
    PurchasePlan,
    ShippingQuote,
)
from .money import Money, ensure_money
from .secrets import redact_text

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

SCHEMA_VERSION: Final[int] = 2
HEARTBEAT_INTERVAL: Final[timedelta] = timedelta(hours=24)

_VALID_PRICE_SOURCES: Final[frozenset[str]] = frozenset(
    {"search", "simulation", "order", "whatsapp"}
)
_VALID_CONFIRMED_BY: Final[frozenset[str]] = frozenset(
    {"auto", "owner", "order_history"}
)

_MIGRATION_V1: Final[tuple[str, ...]] = (
    """
    CREATE TABLE IF NOT EXISTS merchants (
        id TEXT PRIMARY KEY,
        name TEXT NOT NULL,
        kind TEXT NOT NULL,
        base_url TEXT NOT NULL,
        enabled INTEGER NOT NULL DEFAULT 1
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS skus (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        merchant_id TEXT NOT NULL,
        sku TEXT NOT NULL,
        ean TEXT,
        name TEXT NOT NULL,
        brand TEXT,
        pack_qty REAL,
        pack_unit TEXT,
        url TEXT,
        first_seen TEXT NOT NULL,
        last_seen TEXT NOT NULL,
        UNIQUE(merchant_id, sku)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS price_obs (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        sku_id INTEGER NOT NULL,
        ts TEXT NOT NULL,
        price INTEGER NOT NULL,
        list_price INTEGER,
        promo INTEGER NOT NULL DEFAULT 0,
        unit_price_norm INTEGER,
        norm_unit TEXT,
        available INTEGER NOT NULL DEFAULT 1,
        deliverable INTEGER NOT NULL DEFAULT 1,
        source TEXT NOT NULL,
        FOREIGN KEY(sku_id) REFERENCES skus(id) ON DELETE CASCADE
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS shipping_obs (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        merchant_id TEXT NOT NULL,
        ts TEXT NOT NULL,
        subtotal INTEGER NOT NULL,
        fee INTEGER NOT NULL,
        eta_text TEXT,
        min_order INTEGER,
        free_over INTEGER
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS sku_map (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        grocy_product_id INTEGER NOT NULL,
        merchant_id TEXT NOT NULL,
        sku_id INTEGER NOT NULL,
        level TEXT NOT NULL,
        confirmed_by TEXT NOT NULL,
        confirmed_at TEXT NOT NULL,
        active INTEGER NOT NULL DEFAULT 1,
        FOREIGN KEY(sku_id) REFERENCES skus(id) ON DELETE CASCADE
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS orders (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        merchant_id TEXT NOT NULL,
        external_id TEXT NOT NULL,
        placed_at TEXT NOT NULL,
        total INTEGER NOT NULL,
        raw_json_scrubbed TEXT,
        UNIQUE(merchant_id, external_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS order_lines (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        order_id INTEGER NOT NULL,
        sku_id INTEGER NOT NULL,
        qty REAL NOT NULL,
        unit_price INTEGER NOT NULL,
        line_total INTEGER NOT NULL,
        FOREIGN KEY(order_id) REFERENCES orders(id) ON DELETE CASCADE,
        FOREIGN KEY(sku_id) REFERENCES skus(id) ON DELETE CASCADE
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS quotes (
        id TEXT PRIMARY KEY,
        created_at TEXT NOT NULL,
        request_json TEXT NOT NULL,
        plan_json TEXT NOT NULL,
        status TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS cart_snapshots (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        merchant_id TEXT NOT NULL,
        ts TEXT NOT NULL,
        items_json TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS audit_log (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        ts TEXT NOT NULL,
        actor TEXT NOT NULL,
        action TEXT NOT NULL,
        detail_scrubbed TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS rate_limit_state (
        merchant_id TEXT PRIMARY KEY,
        window_date TEXT NOT NULL,
        daily_count INTEGER NOT NULL DEFAULT 0,
        consecutive_failures INTEGER NOT NULL DEFAULT 0,
        backoff_failures INTEGER NOT NULL DEFAULT 0,
        circuit_open_until TEXT,
        backoff_until TEXT,
        alert_sent INTEGER NOT NULL DEFAULT 0,
        last_success_at TEXT,
        last_failure_at TEXT,
        last_error TEXT,
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS cache_entries (
        cache_key TEXT PRIMARY KEY,
        merchant_id TEXT NOT NULL,
        kind TEXT NOT NULL,
        query_key TEXT NOT NULL,
        address_hash TEXT NOT NULL,
        region TEXT NOT NULL,
        value_json TEXT NOT NULL,
        created_at REAL NOT NULL,
        expires_at REAL NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_price_obs_sku_ts ON price_obs(sku_id, ts)",
    "CREATE INDEX IF NOT EXISTS idx_skus_merchant_sku ON skus(merchant_id, sku)",
    "CREATE INDEX IF NOT EXISTS idx_sku_map_grocy_product ON sku_map(grocy_product_id)",
    "CREATE INDEX IF NOT EXISTS idx_shipping_obs_merchant_ts ON shipping_obs(merchant_id, ts)",
    "CREATE INDEX IF NOT EXISTS idx_cart_snapshots_merchant_ts ON cart_snapshots(merchant_id, ts)",
    "CREATE INDEX IF NOT EXISTS idx_orders_merchant_placed ON orders(merchant_id, placed_at)",
    "CREATE INDEX IF NOT EXISTS idx_order_lines_order ON order_lines(order_id)",
    "CREATE INDEX IF NOT EXISTS idx_audit_log_ts ON audit_log(ts)",
    "CREATE INDEX IF NOT EXISTS idx_cache_entries_expires ON cache_entries(expires_at)",
)

_MIGRATION_V2: Final[tuple[str, ...]] = (
    """
    CREATE TABLE IF NOT EXISTS quote_metadata (
        quote_id TEXT PRIMARY KEY REFERENCES quotes(id) ON DELETE CASCADE,
        availabilities_json TEXT NOT NULL DEFAULT '[]',
        shipping_quotes_json TEXT NOT NULL DEFAULT '[]',
        cart_policies_json TEXT NOT NULL DEFAULT '{}',
        approval_json TEXT,
        updated_at TEXT NOT NULL
    )
    """,
)

_MIGRATIONS: Final[tuple[tuple[int, tuple[str, ...]], ...]] = (
    (1, _MIGRATION_V1),
    (2, _MIGRATION_V2),
)


def _to_utc(dt: datetime | None) -> datetime:
    """Return a timezone-aware UTC datetime."""
    if dt is None:
        return datetime.now(tz=UTC)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _format_ts(dt: datetime) -> str:
    """Serialize datetime to canonical UTC ISO-8601 string."""
    return _to_utc(dt).isoformat()


def _parse_ts(raw: str) -> datetime:
    """Parse an ISO-8601 timestamp string to timezone-aware UTC datetime."""
    parsed = datetime.fromisoformat(raw)
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _round_money_decimal(value: Decimal) -> Money:
    """Round a Decimal centavos amount to integer Money using HALF_UP."""
    return ensure_money(
        int(value.quantize(Decimal("1"), rounding=ROUND_HALF_UP)),
        field_name="rounded_money",
    )


@dataclass(frozen=True, slots=True)
class SkuRecord:
    """Stored merchant SKU metadata row (§5.2)."""

    id: int
    merchant_id: str
    sku: str
    ean: str | None
    name: str
    brand: str | None
    pack_qty: float | None
    pack_unit: str | None
    url: str | None
    first_seen: datetime
    last_seen: datetime


@dataclass(frozen=True, slots=True)
class PriceObservation:
    """Stored price/availability observation row (§5.2)."""

    id: int
    sku_id: int
    ts: datetime
    price: Money
    list_price: Money | None
    promo: bool
    unit_price_norm: Money | None
    norm_unit: NormUnit | None
    available: bool
    deliverable: bool
    source: str


@dataclass(frozen=True, slots=True)
class PriceStats:
    """Aggregated price history statistics for a SKU (§15, AC-7)."""

    sku_id: int
    count: int
    min_price: Money
    max_price: Money
    avg_price: Money
    median_90d: Money | None
    latest_price: Money
    previous_price: Money | None
    latest_ts: datetime
    last_change_at: datetime
    pct_vs_median_90d: float | None


@dataclass(frozen=True, slots=True)
class ProductComparisonEntry:
    """Cross-merchant comparison entry for a Grocy product (§15)."""

    grocy_product_id: int
    merchant_id: str
    sku_id: int
    sku: str
    name: str
    brand: str | None
    match_level: MatchLevel
    confirmed_by: str
    latest_obs: PriceObservation | None


@dataclass(frozen=True, slots=True)
class SkuMapEntry:
    """Stored Grocy-product-to-merchant-SKU mapping row (§5.2)."""

    id: int
    grocy_product_id: int
    merchant_id: str
    sku_id: int
    level: MatchLevel
    confirmed_by: str
    confirmed_at: datetime
    active: bool


@dataclass(frozen=True, slots=True)
class QuoteRecord:
    """Stored quote request and PurchasePlan record (§5.2)."""

    id: str
    created_at: datetime
    request_json: str
    plan: PurchasePlan
    status: str


@dataclass(frozen=True, slots=True)
class QuoteMetadataRecord:
    """Stored freshness, cart-policy, and approval metadata for a quote."""

    quote_id: str
    availabilities: tuple[Availability, ...]
    shipping_quotes: tuple[ShippingQuote, ...]
    cart_policies: dict[str, CartPolicyChoice]
    approval: PlanApproval | None
    updated_at: datetime


@dataclass(frozen=True, slots=True)
class AuditLogEntry:
    """Stored scrubbed audit log entry (§5.2, §16)."""

    id: int
    ts: datetime
    actor: str
    action: str
    detail_scrubbed: str


@dataclass(frozen=True, slots=True)
class RateLimitStateRecord:
    """Persisted per-merchant rate-limiter state (§10)."""

    merchant_id: str
    window_date: str
    daily_count: int
    consecutive_failures: int = 0
    backoff_failures: int = 0
    circuit_open_until: datetime | None = None
    backoff_until: datetime | None = None
    alert_sent: bool = False
    last_success_at: datetime | None = None
    last_failure_at: datetime | None = None
    last_error: str | None = None
    updated_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class CacheEntryRecord:
    """Persisted cache entry row for ResponseCache."""

    cache_key: str
    merchant_id: str
    kind: str
    query_key: str
    address_hash: str
    region: str
    value_json: str
    created_at: float
    expires_at: float


class GroceryStore:
    """Thread-safe SQLite store with schema migrations and async wrappers."""

    def __init__(self, db_path: str | Path = ":memory:") -> None:
        self._db_path = str(db_path)
        self._lock = RLock()
        self._conn: sqlite3.Connection | None = None

    @property
    def db_path(self) -> str:
        """Return configured SQLite path or ':memory:'."""
        return self._db_path

    def _connect(self) -> sqlite3.Connection:
        with self._lock:
            if self._conn is None:
                if self._db_path != ":memory:":
                    Path(self._db_path).parent.mkdir(parents=True, exist_ok=True)
                conn = sqlite3.connect(self._db_path, check_same_thread=False)
                conn.row_factory = sqlite3.Row
                conn.execute("PRAGMA foreign_keys = ON")
                if self._db_path != ":memory:":
                    conn.execute("PRAGMA journal_mode = WAL")
                self._conn = conn
            return self._conn

    def initialize(self) -> int:
        """Open connection if needed and run idempotent PRAGMA user_version migrations."""
        with self._lock:
            conn = self._connect()
            current_version = int(conn.execute("PRAGMA user_version").fetchone()[0])
            for target_version, statements in _MIGRATIONS:
                if current_version < target_version:
                    with conn:
                        for stmt in statements:
                            conn.execute(stmt)
                        conn.execute(f"PRAGMA user_version = {target_version}")
                    current_version = target_version
            return current_version

    def get_schema_version(self) -> int:
        """Return current SQLite PRAGMA user_version."""
        with self._lock:
            conn = self._connect()
            return int(conn.execute("PRAGMA user_version").fetchone()[0])

    def close(self) -> None:
        """Close the SQLite connection."""
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None

    def __enter__(self) -> GroceryStore:
        self.initialize()
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    # ------------------------------------------------------------------
    # Merchants CRUD
    # ------------------------------------------------------------------

    def upsert_merchant(self, merchant: Merchant) -> None:
        """Insert or update a Merchant record."""
        with self._lock:
            conn = self._connect()
            with conn:
                conn.execute(
                    """
                    INSERT INTO merchants (id, name, kind, base_url, enabled)
                    VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(id) DO UPDATE SET
                        name = excluded.name,
                        kind = excluded.kind,
                        base_url = excluded.base_url,
                        enabled = excluded.enabled
                    """,
                    (
                        merchant.id,
                        merchant.name,
                        merchant.kind,
                        merchant.base_url,
                        1 if merchant.enabled else 0,
                    ),
                )

    def get_merchant(self, merchant_id: str) -> Merchant | None:
        """Fetch a Merchant by ID, or None if not found."""
        with self._lock:
            conn = self._connect()
            row = conn.execute(
                "SELECT id, name, kind, base_url, enabled FROM merchants WHERE id = ?",
                (merchant_id,),
            ).fetchone()
            if row is None:
                return None
            return self._row_to_merchant(row)

    def list_merchants(self, *, enabled_only: bool = False) -> list[Merchant]:
        """List stored merchants ordered by ID."""
        with self._lock:
            conn = self._connect()
            sql = "SELECT id, name, kind, base_url, enabled FROM merchants"
            if enabled_only:
                sql += " WHERE enabled = 1"
            sql += " ORDER BY id ASC"
            rows = conn.execute(sql).fetchall()
            return [self._row_to_merchant(row) for row in rows]

    @staticmethod
    def _row_to_merchant(row: sqlite3.Row) -> Merchant:
        kind: MerchantKind = row["kind"]
        return Merchant(
            id=str(row["id"]),
            name=str(row["name"]),
            kind=kind,
            base_url=str(row["base_url"]),
            enabled=bool(row["enabled"]),
        )

    # ------------------------------------------------------------------
    # SKUs CRUD
    # ------------------------------------------------------------------

    def upsert_sku(
        self,
        merchant_id: str,
        sku: str,
        name: str,
        *,
        ean: str | None = None,
        brand: str | None = None,
        pack_qty: float | None = None,
        pack_unit: str | None = None,
        url: str | None = None,
        seen_at: datetime | None = None,
    ) -> int:
        """Insert or update a SKU row and return its integer primary key."""
        seen_str = _format_ts(_to_utc(seen_at))
        with self._lock:
            conn = self._connect()
            with conn:
                conn.execute(
                    """
                    INSERT INTO skus (
                        merchant_id, sku, ean, name, brand,
                        pack_qty, pack_unit, url, first_seen, last_seen
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(merchant_id, sku) DO UPDATE SET
                        ean = COALESCE(excluded.ean, skus.ean),
                        name = excluded.name,
                        brand = COALESCE(excluded.brand, skus.brand),
                        pack_qty = COALESCE(excluded.pack_qty, skus.pack_qty),
                        pack_unit = COALESCE(excluded.pack_unit, skus.pack_unit),
                        url = COALESCE(excluded.url, skus.url),
                        last_seen = excluded.last_seen
                    """,
                    (
                        merchant_id,
                        sku,
                        ean,
                        name,
                        brand,
                        pack_qty,
                        pack_unit,
                        url,
                        seen_str,
                        seen_str,
                    ),
                )
                row = conn.execute(
                    "SELECT id FROM skus WHERE merchant_id = ? AND sku = ?",
                    (merchant_id, sku),
                ).fetchone()
                assert row is not None
                return int(row["id"])

    def get_sku(self, sku_id: int) -> SkuRecord | None:
        """Fetch a SKU record by integer primary key."""
        with self._lock:
            conn = self._connect()
            row = conn.execute(
                """
                SELECT id, merchant_id, sku, ean, name, brand,
                       pack_qty, pack_unit, url, first_seen, last_seen
                FROM skus WHERE id = ?
                """,
                (sku_id,),
            ).fetchone()
            return self._row_to_sku(row) if row is not None else None

    def get_sku_by_merchant_sku(self, merchant_id: str, sku: str) -> SkuRecord | None:
        """Fetch a SKU record by (merchant_id, sku)."""
        with self._lock:
            conn = self._connect()
            row = conn.execute(
                """
                SELECT id, merchant_id, sku, ean, name, brand,
                       pack_qty, pack_unit, url, first_seen, last_seen
                FROM skus WHERE merchant_id = ? AND sku = ?
                """,
                (merchant_id, sku),
            ).fetchone()
            return self._row_to_sku(row) if row is not None else None

    def list_skus(self, merchant_id: str | None = None) -> list[SkuRecord]:
        """List stored SKU records optionally filtered by merchant_id."""
        with self._lock:
            conn = self._connect()
            if merchant_id is not None:
                rows = conn.execute(
                    """
                    SELECT id, merchant_id, sku, ean, name, brand,
                           pack_qty, pack_unit, url, first_seen, last_seen
                    FROM skus WHERE merchant_id = ? ORDER BY id ASC
                    """,
                    (merchant_id,),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT id, merchant_id, sku, ean, name, brand,
                           pack_qty, pack_unit, url, first_seen, last_seen
                    FROM skus ORDER BY id ASC
                    """
                ).fetchall()
            return [self._row_to_sku(row) for row in rows]

    @staticmethod
    def _row_to_sku(row: sqlite3.Row) -> SkuRecord:
        return SkuRecord(
            id=int(row["id"]),
            merchant_id=str(row["merchant_id"]),
            sku=str(row["sku"]),
            ean=str(row["ean"]) if row["ean"] is not None else None,
            name=str(row["name"]),
            brand=str(row["brand"]) if row["brand"] is not None else None,
            pack_qty=float(row["pack_qty"]) if row["pack_qty"] is not None else None,
            pack_unit=str(row["pack_unit"]) if row["pack_unit"] is not None else None,
            url=str(row["url"]) if row["url"] is not None else None,
            first_seen=_parse_ts(str(row["first_seen"])),
            last_seen=_parse_ts(str(row["last_seen"])),
        )

    # ------------------------------------------------------------------
    # Price observations & history queries (§5.2, AC-7)
    # ------------------------------------------------------------------

    def record_price_obs(
        self,
        sku_id: int,
        *,
        price: Money,
        ts: datetime | None = None,
        list_price: Money | None = None,
        promo: bool = False,
        unit_price_norm: Money | None = None,
        norm_unit: NormUnit | None = None,
        available: bool = True,
        deliverable: bool = True,
        source: str = "search",
    ) -> int | None:
        """Record price observation ONLY if state changed or last write >= 24h ago.

        Returns the newly inserted observation id, or None if suppressed by
        change-only + 24h heartbeat deduplication.
        """
        checked_price = ensure_money(price, field_name="price")
        checked_list_price = (
            ensure_money(list_price, field_name="list_price")
            if list_price is not None
            else None
        )
        checked_unit_norm = (
            ensure_money(unit_price_norm, field_name="unit_price_norm")
            if unit_price_norm is not None
            else None
        )
        if source not in _VALID_PRICE_SOURCES:
            raise ValueError(f"Invalid price observation source: {source!r}")

        obs_ts = _to_utc(ts)
        promo_int = 1 if promo else 0
        avail_int = 1 if available else 0
        deliv_int = 1 if deliverable else 0

        with self._lock:
            conn = self._connect()
            latest = conn.execute(
                """
                SELECT id, ts, price, list_price, promo, available, deliverable
                FROM price_obs
                WHERE sku_id = ?
                ORDER BY ts DESC, id DESC
                LIMIT 1
                """,
                (sku_id,),
            ).fetchone()

            if latest is not None:
                last_ts = _parse_ts(str(latest["ts"]))
                changed = (
                    int(latest["price"]) != checked_price
                    or latest["list_price"] != checked_list_price
                    or int(latest["promo"]) != promo_int
                    or int(latest["available"]) != avail_int
                    or int(latest["deliverable"]) != deliv_int
                )
                heartbeat_due = (obs_ts - last_ts) >= HEARTBEAT_INTERVAL
                if not changed and not heartbeat_due:
                    return None

            with conn:
                cursor = conn.execute(
                    """
                    INSERT INTO price_obs (
                        sku_id, ts, price, list_price, promo,
                        unit_price_norm, norm_unit, available, deliverable, source
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        sku_id,
                        _format_ts(obs_ts),
                        checked_price,
                        checked_list_price,
                        promo_int,
                        checked_unit_norm,
                        norm_unit,
                        avail_int,
                        deliv_int,
                        source,
                    ),
                )
                assert cursor.lastrowid is not None
                return int(cursor.lastrowid)

    def record_offer(
        self,
        offer: Offer,
        *,
        available: bool = True,
        deliverable: bool = True,
        source: str = "search",
    ) -> tuple[int, int | None]:
        """Upsert Offer SKU metadata and record a deduplicated price observation."""
        with self._lock:
            sku_id = self.upsert_sku(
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
            obs_id = self.record_price_obs(
                sku_id,
                price=offer.price,
                ts=offer.observed_at,
                list_price=offer.list_price,
                promo=offer.promo,
                unit_price_norm=offer.unit_price_norm,
                norm_unit=offer.norm_unit,
                available=available,
                deliverable=deliverable,
                source=source,
            )
            return sku_id, obs_id

    def get_latest_price_obs(self, sku_id: int) -> PriceObservation | None:
        """Return the most recent price observation for sku_id."""
        with self._lock:
            conn = self._connect()
            row = conn.execute(
                """
                SELECT id, sku_id, ts, price, list_price, promo,
                       unit_price_norm, norm_unit, available, deliverable, source
                FROM price_obs
                WHERE sku_id = ?
                ORDER BY ts DESC, id DESC
                LIMIT 1
                """,
                (sku_id,),
            ).fetchone()
            return self._row_to_price_obs(row) if row is not None else None

    def get_price_history(
        self,
        sku_id: int,
        *,
        since: datetime | None = None,
        until: datetime | None = None,
        limit: int | None = None,
    ) -> list[PriceObservation]:
        """Return chronological price observations for sku_id."""
        since_str = _format_ts(since) if since is not None else None
        until_str = _format_ts(until) if until is not None else None
        limit_val = limit if limit is not None else -1
        with self._lock:
            conn = self._connect()
            rows = conn.execute(
                """
                SELECT id, sku_id, ts, price, list_price, promo,
                       unit_price_norm, norm_unit, available, deliverable, source
                FROM price_obs
                WHERE sku_id = ?
                  AND (? IS NULL OR ts >= ?)
                  AND (? IS NULL OR ts <= ?)
                ORDER BY ts ASC, id ASC
                LIMIT ?
                """,
                (sku_id, since_str, since_str, until_str, until_str, limit_val),
            ).fetchall()
            return [self._row_to_price_obs(row) for row in rows]

    def get_price_stats(
        self,
        sku_id: int,
        *,
        now: datetime | None = None,
        window_days: int = 90,
    ) -> PriceStats | None:
        """Compute min/avg/max, last change, and 90-day median stats for WP8 GUI."""
        history = self.get_price_history(sku_id)
        if not history:
            return None

        prices = [obs.price for obs in history]
        min_price = min(prices)
        max_price = max(prices)
        avg_price = _round_money_decimal(Decimal(sum(prices)) / Decimal(len(prices)))

        latest = history[-1]
        previous_price: Money | None = None
        last_change_at = history[0].ts
        for idx in range(len(history) - 1, 0, -1):
            if history[idx].price != history[idx - 1].price:
                previous_price = history[idx - 1].price
                last_change_at = history[idx].ts
                break

        ref_now = _to_utc(now) if now is not None else latest.ts
        cutoff = ref_now - timedelta(days=window_days)
        window_prices = sorted(obs.price for obs in history if obs.ts >= cutoff)

        median_90d: Money | None = None
        pct_vs_median: float | None = None
        if window_prices:
            mid = len(window_prices) // 2
            if len(window_prices) % 2 == 1:
                median_90d = window_prices[mid]
            else:
                median_90d = _round_money_decimal(
                    Decimal(window_prices[mid - 1] + window_prices[mid]) / Decimal(2)
                )
            if median_90d > 0:
                pct_vs_median = round(
                    ((latest.price - median_90d) / median_90d) * 100.0,
                    2,
                )

        return PriceStats(
            sku_id=sku_id,
            count=len(history),
            min_price=min_price,
            max_price=max_price,
            avg_price=avg_price,
            median_90d=median_90d,
            latest_price=latest.price,
            previous_price=previous_price,
            latest_ts=latest.ts,
            last_change_at=last_change_at,
            pct_vs_median_90d=pct_vs_median,
        )

    def get_price_series(
        self,
        sku_id: int,
        *,
        since: datetime | None = None,
        until: datetime | None = None,
    ) -> list[dict[str, Any]]:
        """Return JSON-serializable time-series points for WP8 GUI charts."""
        history = self.get_price_history(sku_id, since=since, until=until)
        return [
            {
                "ts": _format_ts(obs.ts),
                "price": obs.price,
                "list_price": obs.list_price,
                "promo": obs.promo,
                "unit_price_norm": obs.unit_price_norm,
                "norm_unit": obs.norm_unit,
                "available": obs.available,
                "deliverable": obs.deliverable,
                "source": obs.source,
            }
            for obs in history
        ]

    def get_product_price_comparison(
        self,
        grocy_product_id: int,
    ) -> list[ProductComparisonEntry]:
        """Return active mapped merchant SKUs and latest prices for a Grocy product."""
        entries: list[ProductComparisonEntry] = []
        for mapping in self.get_sku_maps_for_product(grocy_product_id, active_only=True):
            sku_rec = self.get_sku(mapping.sku_id)
            if sku_rec is None:
                continue
            latest_obs = self.get_latest_price_obs(mapping.sku_id)
            entries.append(
                ProductComparisonEntry(
                    grocy_product_id=grocy_product_id,
                    merchant_id=mapping.merchant_id,
                    sku_id=mapping.sku_id,
                    sku=sku_rec.sku,
                    name=sku_rec.name,
                    brand=sku_rec.brand,
                    match_level=mapping.level,
                    confirmed_by=mapping.confirmed_by,
                    latest_obs=latest_obs,
                )
            )
        return entries

    @staticmethod
    def _row_to_price_obs(row: sqlite3.Row) -> PriceObservation:
        norm_unit_raw = row["norm_unit"]
        norm_unit: NormUnit | None = (
            str(norm_unit_raw)  # type: ignore[assignment]
            if norm_unit_raw is not None
            else None
        )
        return PriceObservation(
            id=int(row["id"]),
            sku_id=int(row["sku_id"]),
            ts=_parse_ts(str(row["ts"])),
            price=int(row["price"]),
            list_price=int(row["list_price"]) if row["list_price"] is not None else None,
            promo=bool(row["promo"]),
            unit_price_norm=(
                int(row["unit_price_norm"])
                if row["unit_price_norm"] is not None
                else None
            ),
            norm_unit=norm_unit,
            available=bool(row["available"]),
            deliverable=bool(row["deliverable"]),
            source=str(row["source"]),
        )

    # ------------------------------------------------------------------
    # Shipping observations
    # ------------------------------------------------------------------

    def record_shipping_obs(self, quote: ShippingQuote) -> int:
        """Persist a ShippingQuote observation row and return its row id."""
        with self._lock:
            conn = self._connect()
            with conn:
                cursor = conn.execute(
                    """
                    INSERT INTO shipping_obs (
                        merchant_id, ts, subtotal, fee, eta_text, min_order, free_over
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        quote.merchant_id,
                        _format_ts(quote.observed_at),
                        quote.subtotal,
                        quote.fee,
                        quote.eta_text,
                        quote.min_order,
                        quote.free_over,
                    ),
                )
                assert cursor.lastrowid is not None
                return int(cursor.lastrowid)

    def get_shipping_history(
        self,
        merchant_id: str,
        *,
        since: datetime | None = None,
        limit: int = 100,
    ) -> list[ShippingQuote]:
        """Fetch stored ShippingQuote observations for merchant_id."""
        with self._lock:
            conn = self._connect()
            params: list[Any] = [merchant_id]
            sql = (
                "SELECT merchant_id, ts, subtotal, fee, eta_text, min_order, free_over "
                "FROM shipping_obs WHERE merchant_id = ?"
            )
            if since is not None:
                sql += " AND ts >= ?"
                params.append(_format_ts(since))
            sql += " ORDER BY ts DESC, id DESC LIMIT ?"
            params.append(limit)
            rows = conn.execute(sql, params).fetchall()
            return [
                ShippingQuote(
                    merchant_id=str(row["merchant_id"]),
                    subtotal=int(row["subtotal"]),
                    fee=int(row["fee"]),
                    eta_text=str(row["eta_text"]) if row["eta_text"] is not None else None,
                    min_order=(
                        int(row["min_order"]) if row["min_order"] is not None else None
                    ),
                    free_over=(
                        int(row["free_over"]) if row["free_over"] is not None else None
                    ),
                    observed_at=_parse_ts(str(row["ts"])),
                )
                for row in rows
            ]

    # ------------------------------------------------------------------
    # SKU mappings
    # ------------------------------------------------------------------

    def upsert_sku_map(
        self,
        grocy_product_id: int,
        merchant_id: str,
        sku_id: int,
        *,
        level: MatchLevel,
        confirmed_by: str,
        confirmed_at: datetime | None = None,
        active: bool = True,
    ) -> int:
        """Create or update a Grocy product <-> merchant SKU mapping."""
        if confirmed_by not in _VALID_CONFIRMED_BY:
            raise ValueError(f"Invalid confirmed_by value: {confirmed_by!r}")
        ts_str = _format_ts(_to_utc(confirmed_at))
        active_int = 1 if active else 0

        with self._lock:
            conn = self._connect()
            with conn:
                if active:
                    conn.execute(
                        """
                        UPDATE sku_map
                        SET active = 0
                        WHERE grocy_product_id = ? AND merchant_id = ? AND sku_id != ?
                        """,
                        (grocy_product_id, merchant_id, sku_id),
                    )
                existing = conn.execute(
                    """
                    SELECT id FROM sku_map
                    WHERE grocy_product_id = ? AND merchant_id = ? AND sku_id = ?
                    LIMIT 1
                    """,
                    (grocy_product_id, merchant_id, sku_id),
                ).fetchone()
                if existing is not None:
                    map_id = int(existing["id"])
                    conn.execute(
                        """
                        UPDATE sku_map
                        SET level = ?, confirmed_by = ?, confirmed_at = ?, active = ?
                        WHERE id = ?
                        """,
                        (level, confirmed_by, ts_str, active_int, map_id),
                    )
                    return map_id

                cursor = conn.execute(
                    """
                    INSERT INTO sku_map (
                        grocy_product_id, merchant_id, sku_id,
                        level, confirmed_by, confirmed_at, active
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        grocy_product_id,
                        merchant_id,
                        sku_id,
                        level,
                        confirmed_by,
                        ts_str,
                        active_int,
                    ),
                )
                assert cursor.lastrowid is not None
                return int(cursor.lastrowid)

    def get_sku_map(
        self,
        grocy_product_id: int,
        merchant_id: str,
        *,
        active_only: bool = True,
    ) -> SkuMapEntry | None:
        """Return the mapping for (grocy_product_id, merchant_id) if present."""
        with self._lock:
            conn = self._connect()
            sql = (
                "SELECT id, grocy_product_id, merchant_id, sku_id, "
                "level, confirmed_by, confirmed_at, active "
                "FROM sku_map WHERE grocy_product_id = ? AND merchant_id = ?"
            )
            if active_only:
                sql += " AND active = 1"
            sql += " ORDER BY id DESC LIMIT 1"
            row = conn.execute(sql, (grocy_product_id, merchant_id)).fetchone()
            return self._row_to_sku_map(row) if row is not None else None

    def get_sku_maps_for_product(
        self,
        grocy_product_id: int,
        *,
        active_only: bool = True,
    ) -> list[SkuMapEntry]:
        """List all merchant SKU mappings for a Grocy product."""
        with self._lock:
            conn = self._connect()
            sql = (
                "SELECT id, grocy_product_id, merchant_id, sku_id, "
                "level, confirmed_by, confirmed_at, active "
                "FROM sku_map WHERE grocy_product_id = ?"
            )
            if active_only:
                sql += " AND active = 1"
            sql += " ORDER BY merchant_id ASC, id DESC"
            rows = conn.execute(sql, (grocy_product_id,)).fetchall()
            return [self._row_to_sku_map(row) for row in rows]

    def deactivate_sku_map(self, map_id: int) -> None:
        """Mark a sku_map row inactive."""
        with self._lock:
            conn = self._connect()
            with conn:
                conn.execute("UPDATE sku_map SET active = 0 WHERE id = ?", (map_id,))

    @staticmethod
    def _row_to_sku_map(row: sqlite3.Row) -> SkuMapEntry:
        level: MatchLevel = row["level"]
        return SkuMapEntry(
            id=int(row["id"]),
            grocy_product_id=int(row["grocy_product_id"]),
            merchant_id=str(row["merchant_id"]),
            sku_id=int(row["sku_id"]),
            level=level,
            confirmed_by=str(row["confirmed_by"]),
            confirmed_at=_parse_ts(str(row["confirmed_at"])),
            active=bool(row["active"]),
        )

    # ------------------------------------------------------------------
    # Orders & order lines
    # ------------------------------------------------------------------

    def record_order(self, order: Order) -> int:
        """Idempotently store an Order and its OrderLines, scrubbing raw JSON."""
        scrubbed_raw = (
            redact_text(order.raw_json_scrubbed)
            if order.raw_json_scrubbed is not None
            else None
        )
        placed_str = _format_ts(order.placed_at)

        with self._lock:
            conn = self._connect()
            with conn:
                conn.execute(
                    """
                    INSERT INTO orders (
                        merchant_id, external_id, placed_at, total, raw_json_scrubbed
                    )
                    VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(merchant_id, external_id) DO UPDATE SET
                        placed_at = excluded.placed_at,
                        total = excluded.total,
                        raw_json_scrubbed = COALESCE(
                            excluded.raw_json_scrubbed, orders.raw_json_scrubbed
                        )
                    """,
                    (
                        order.merchant_id,
                        order.external_id,
                        placed_str,
                        order.total,
                        scrubbed_raw,
                    ),
                )
                row = conn.execute(
                    "SELECT id FROM orders WHERE merchant_id = ? AND external_id = ?",
                    (order.merchant_id, order.external_id),
                ).fetchone()
                assert row is not None
                order_id = int(row["id"])

                conn.execute("DELETE FROM order_lines WHERE order_id = ?", (order_id,))
                for line in order.lines:
                    sku_id = self.upsert_sku(
                        order.merchant_id,
                        line.sku,
                        line.name,
                        ean=line.ean,
                        seen_at=order.placed_at,
                    )
                    conn.execute(
                        """
                        INSERT INTO order_lines (
                            order_id, sku_id, qty, unit_price, line_total
                        )
                        VALUES (?, ?, ?, ?, ?)
                        """,
                        (order_id, sku_id, line.qty, line.unit_price, line.line_total),
                    )
                return order_id

    def get_orders(
        self,
        merchant_id: str | None = None,
        *,
        since: datetime | None = None,
        limit: int = 100,
    ) -> list[Order]:
        """Fetch stored Orders with their OrderLines."""
        since_str = _format_ts(since) if since is not None else None
        with self._lock:
            conn = self._connect()
            order_rows = conn.execute(
                """
                SELECT id, merchant_id, external_id, placed_at, total, raw_json_scrubbed
                FROM orders
                WHERE (? IS NULL OR merchant_id = ?)
                  AND (? IS NULL OR placed_at >= ?)
                ORDER BY placed_at DESC, id DESC
                LIMIT ?
                """,
                (merchant_id, merchant_id, since_str, since_str, limit),
            ).fetchall()

            results: list[Order] = []
            for o_row in order_rows:
                line_rows = conn.execute(
                    """
                    SELECT ol.qty, ol.unit_price, ol.line_total, s.sku, s.ean, s.name
                    FROM order_lines ol
                    JOIN skus s ON s.id = ol.sku_id
                    WHERE ol.order_id = ?
                    ORDER BY ol.id ASC
                    """,
                    (int(o_row["id"]),),
                ).fetchall()
                lines = tuple(
                    OrderLine(
                        sku=str(lr["sku"]),
                        ean=str(lr["ean"]) if lr["ean"] is not None else None,
                        name=str(lr["name"]),
                        qty=float(lr["qty"]),
                        unit_price=int(lr["unit_price"]),
                        line_total=int(lr["line_total"]),
                    )
                    for lr in line_rows
                )
                results.append(
                    Order(
                        merchant_id=str(o_row["merchant_id"]),
                        external_id=str(o_row["external_id"]),
                        placed_at=_parse_ts(str(o_row["placed_at"])),
                        total=int(o_row["total"]),
                        lines=lines,
                        raw_json_scrubbed=(
                            str(o_row["raw_json_scrubbed"])
                            if o_row["raw_json_scrubbed"] is not None
                            else None
                        ),
                    )
                )
            return results

    # ------------------------------------------------------------------
    # Quotes
    # ------------------------------------------------------------------

    def save_quote(
        self,
        quote_id: str,
        request_payload: Mapping[str, Any] | Sequence[Any] | str,
        plan: PurchasePlan,
        *,
        status: str = "proposed",
        created_at: datetime | None = None,
    ) -> None:
        """Persist or update a quote request and its serialized PurchasePlan."""
        req_json = (
            request_payload
            if isinstance(request_payload, str)
            else json.dumps(request_payload, sort_keys=True, ensure_ascii=False)
        )
        created_str = _format_ts(_to_utc(created_at or plan.generated_at))
        plan_json = plan.to_json()

        with self._lock:
            conn = self._connect()
            with conn:
                conn.execute(
                    """
                    INSERT INTO quotes (id, created_at, request_json, plan_json, status)
                    VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(id) DO UPDATE SET
                        request_json = excluded.request_json,
                        plan_json = excluded.plan_json,
                        status = excluded.status
                    """,
                    (quote_id, created_str, req_json, plan_json, status),
                )

    def update_quote_status(self, quote_id: str, status: str) -> None:
        """Update status for an existing quote row."""
        with self._lock:
            conn = self._connect()
            with conn:
                conn.execute(
                    "UPDATE quotes SET status = ? WHERE id = ?",
                    (status, quote_id),
                )

    def get_quote(self, quote_id: str) -> QuoteRecord | None:
        """Fetch a quote record by ID."""
        with self._lock:
            conn = self._connect()
            row = conn.execute(
                "SELECT id, created_at, request_json, plan_json, status FROM quotes WHERE id = ?",
                (quote_id,),
            ).fetchone()
            return self._row_to_quote(row) if row is not None else None

    def list_quotes(self, *, limit: int = 50) -> list[QuoteRecord]:
        """List quotes ordered newest-first for WP8 GUI."""
        with self._lock:
            conn = self._connect()
            rows = conn.execute(
                """
                SELECT id, created_at, request_json, plan_json, status
                FROM quotes
                ORDER BY created_at DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
            return [self._row_to_quote(row) for row in rows]

    @staticmethod
    def _row_to_quote(row: sqlite3.Row) -> QuoteRecord:
        return QuoteRecord(
            id=str(row["id"]),
            created_at=_parse_ts(str(row["created_at"])),
            request_json=str(row["request_json"]),
            plan=PurchasePlan.from_json(str(row["plan_json"])),
            status=str(row["status"]),
        )

    def save_quote_metadata(
        self,
        quote_id: str,
        *,
        availabilities: Sequence[Availability] = (),
        shipping_quotes: Sequence[ShippingQuote] = (),
        cart_policies: Mapping[str, CartPolicyChoice] | None = None,
        approval: PlanApproval | None = None,
        updated_at: datetime | None = None,
    ) -> None:
        """Persist quote freshness, cart policies, and optional approval across restarts."""
        avail_json = json.dumps(
            [a.to_dict() for a in availabilities], sort_keys=True, ensure_ascii=False
        )
        ship_json = json.dumps(
            [s.to_dict() for s in shipping_quotes], sort_keys=True, ensure_ascii=False
        )
        pol_json = json.dumps(
            {k: v.to_dict() for k, v in (cart_policies or {}).items()},
            sort_keys=True,
            ensure_ascii=False,
        )
        approval_json = (
            json.dumps(approval.to_dict(), sort_keys=True, ensure_ascii=False)
            if approval is not None
            else None
        )
        ts_str = _format_ts(_to_utc(updated_at))
        with self._lock:
            conn = self._connect()
            with conn:
                conn.execute(
                    """
                    INSERT INTO quote_metadata (
                        quote_id, availabilities_json, shipping_quotes_json,
                        cart_policies_json, approval_json, updated_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(quote_id) DO UPDATE SET
                        availabilities_json = excluded.availabilities_json,
                        shipping_quotes_json = excluded.shipping_quotes_json,
                        cart_policies_json = excluded.cart_policies_json,
                        approval_json = COALESCE(
                            excluded.approval_json, quote_metadata.approval_json
                        ),
                        updated_at = excluded.updated_at
                    """,
                    (quote_id, avail_json, ship_json, pol_json, approval_json, ts_str),
                )

    def save_quote_approval(
        self,
        quote_id: str,
        approval: PlanApproval,
        *,
        updated_at: datetime | None = None,
    ) -> None:
        """Persist or update the owner's PlanApproval for an existing quote."""
        approval_json = json.dumps(approval.to_dict(), sort_keys=True, ensure_ascii=False)
        ts_str = _format_ts(_to_utc(updated_at))
        with self._lock:
            conn = self._connect()
            with conn:
                conn.execute(
                    """
                    INSERT INTO quote_metadata (quote_id, approval_json, updated_at)
                    VALUES (?, ?, ?)
                    ON CONFLICT(quote_id) DO UPDATE SET
                        approval_json = excluded.approval_json,
                        updated_at = excluded.updated_at
                    """,
                    (quote_id, approval_json, ts_str),
                )

    def get_quote_metadata(self, quote_id: str) -> QuoteMetadataRecord | None:
        """Load persisted freshness, policy, and approval metadata for quote_id."""
        with self._lock:
            conn = self._connect()
            row = conn.execute(
                """
                SELECT quote_id, availabilities_json, shipping_quotes_json,
                       cart_policies_json, approval_json, updated_at
                FROM quote_metadata
                WHERE quote_id = ?
                """,
                (quote_id,),
            ).fetchone()
            if row is None:
                return None
            avails_raw = json.loads(str(row["availabilities_json"]))
            ships_raw = json.loads(str(row["shipping_quotes_json"]))
            pols_raw = json.loads(str(row["cart_policies_json"]))
            approval_raw = row["approval_json"]
            return QuoteMetadataRecord(
                quote_id=str(row["quote_id"]),
                availabilities=tuple(Availability.from_dict(a) for a in avails_raw),
                shipping_quotes=tuple(ShippingQuote.from_dict(s) for s in ships_raw),
                cart_policies={
                    str(k): CartPolicyChoice.from_dict(v) for k, v in pols_raw.items()
                },
                approval=(
                    PlanApproval.from_dict(json.loads(str(approval_raw)))
                    if approval_raw is not None
                    else None
                ),
                updated_at=_parse_ts(str(row["updated_at"])),
            )

    # ------------------------------------------------------------------
    # Cart snapshots (INV-2 safety / restore)
    # ------------------------------------------------------------------

    def save_cart_snapshot(self, snapshot: CartSnapshot) -> int:
        """Persist a CartSnapshot and return its row id."""
        payload = json.dumps(
            {
                "snapshot_id": snapshot.snapshot_id,
                "subtotal": snapshot.subtotal,
                "items": [item.to_dict() for item in snapshot.items],
            },
            sort_keys=True,
            ensure_ascii=False,
        )
        with self._lock:
            conn = self._connect()
            with conn:
                cursor = conn.execute(
                    """
                    INSERT INTO cart_snapshots (merchant_id, ts, items_json)
                    VALUES (?, ?, ?)
                    """,
                    (snapshot.merchant_id, _format_ts(snapshot.captured_at), payload),
                )
                assert cursor.lastrowid is not None
                return int(cursor.lastrowid)

    def get_latest_cart_snapshot(self, merchant_id: str) -> CartSnapshot | None:
        """Return the latest CartSnapshot for merchant_id for INV-2 restore."""
        with self._lock:
            conn = self._connect()
            row = conn.execute(
                """
                SELECT id, merchant_id, ts, items_json
                FROM cart_snapshots
                WHERE merchant_id = ?
                ORDER BY ts DESC, id DESC
                LIMIT 1
                """,
                (merchant_id,),
            ).fetchone()
            return self._row_to_cart_snapshot(row) if row is not None else None

    def list_cart_snapshots(
        self,
        merchant_id: str,
        *,
        limit: int = 20,
    ) -> list[CartSnapshot]:
        """List recent CartSnapshots for merchant_id newest-first."""
        with self._lock:
            conn = self._connect()
            rows = conn.execute(
                """
                SELECT id, merchant_id, ts, items_json
                FROM cart_snapshots
                WHERE merchant_id = ?
                ORDER BY ts DESC, id DESC
                LIMIT ?
                """,
                (merchant_id, limit),
            ).fetchall()
            return [self._row_to_cart_snapshot(row) for row in rows]

    @staticmethod
    def _row_to_cart_snapshot(row: sqlite3.Row) -> CartSnapshot:
        decoded = json.loads(str(row["items_json"]))
        if isinstance(decoded, list):
            items = tuple(CartItem.from_dict(item) for item in decoded)
            subtotal = sum(item.line_total for item in items)
            snapshot_id = f"snap-{row['id']}"
        else:
            items = tuple(CartItem.from_dict(item) for item in decoded.get("items", ()))
            subtotal = int(decoded.get("subtotal", sum(i.line_total for i in items)))
            snapshot_id = str(decoded.get("snapshot_id", f"snap-{row['id']}"))
        return CartSnapshot(
            merchant_id=str(row["merchant_id"]),
            captured_at=_parse_ts(str(row["ts"])),
            items=items,
            subtotal=subtotal,
            snapshot_id=snapshot_id,
        )

    # ------------------------------------------------------------------
    # Audit log (INV-3 scrubbed)
    # ------------------------------------------------------------------

    def record_audit(
        self,
        actor: str,
        action: str,
        detail: str = "",
        *,
        ts: datetime | None = None,
    ) -> int:
        """Append a scrubbed audit log entry (INV-3)."""
        scrubbed_detail = redact_text(detail)
        with self._lock:
            conn = self._connect()
            with conn:
                cursor = conn.execute(
                    """
                    INSERT INTO audit_log (ts, actor, action, detail_scrubbed)
                    VALUES (?, ?, ?, ?)
                    """,
                    (_format_ts(_to_utc(ts)), actor, action, scrubbed_detail),
                )
                assert cursor.lastrowid is not None
                return int(cursor.lastrowid)

    def list_audit_log(
        self,
        *,
        actor: str | None = None,
        action: str | None = None,
        limit: int = 100,
    ) -> list[AuditLogEntry]:
        """Query recent audit log entries newest-first."""
        with self._lock:
            conn = self._connect()
            rows = conn.execute(
                """
                SELECT id, ts, actor, action, detail_scrubbed
                FROM audit_log
                WHERE (? IS NULL OR actor = ?)
                  AND (? IS NULL OR action = ?)
                ORDER BY ts DESC, id DESC
                LIMIT ?
                """,
                (actor, actor, action, action, limit),
            ).fetchall()
            return [
                AuditLogEntry(
                    id=int(row["id"]),
                    ts=_parse_ts(str(row["ts"])),
                    actor=str(row["actor"]),
                    action=str(row["action"]),
                    detail_scrubbed=str(row["detail_scrubbed"]),
                )
                for row in rows
            ]

    # ------------------------------------------------------------------
    # Rate limiter state persistence (§10)
    # ------------------------------------------------------------------

    def get_rate_limit_state(self, merchant_id: str) -> RateLimitStateRecord | None:
        """Load persisted rate-limiter counters and breaker timestamps for merchant_id."""
        with self._lock:
            conn = self._connect()
            row = conn.execute(
                """
                SELECT merchant_id, window_date, daily_count, consecutive_failures,
                       backoff_failures, circuit_open_until, backoff_until, alert_sent,
                       last_success_at, last_failure_at, last_error, updated_at
                FROM rate_limit_state
                WHERE merchant_id = ?
                """,
                (merchant_id,),
            ).fetchone()
            if row is None:
                return None
            return RateLimitStateRecord(
                merchant_id=str(row["merchant_id"]),
                window_date=str(row["window_date"]),
                daily_count=int(row["daily_count"]),
                consecutive_failures=int(row["consecutive_failures"]),
                backoff_failures=int(row["backoff_failures"]),
                circuit_open_until=(
                    _parse_ts(str(row["circuit_open_until"]))
                    if row["circuit_open_until"] is not None
                    else None
                ),
                backoff_until=(
                    _parse_ts(str(row["backoff_until"]))
                    if row["backoff_until"] is not None
                    else None
                ),
                alert_sent=bool(row["alert_sent"]),
                last_success_at=(
                    _parse_ts(str(row["last_success_at"]))
                    if row["last_success_at"] is not None
                    else None
                ),
                last_failure_at=(
                    _parse_ts(str(row["last_failure_at"]))
                    if row["last_failure_at"] is not None
                    else None
                ),
                last_error=(
                    str(row["last_error"]) if row["last_error"] is not None else None
                ),
                updated_at=(
                    _parse_ts(str(row["updated_at"]))
                    if row["updated_at"] is not None
                    else None
                ),
            )

    def upsert_rate_limit_state(self, state: RateLimitStateRecord) -> None:
        """Persist per-merchant rate-limiter counters and circuit-breaker state."""
        updated = _format_ts(_to_utc(state.updated_at))
        with self._lock:
            conn = self._connect()
            with conn:
                conn.execute(
                    """
                    INSERT INTO rate_limit_state (
                        merchant_id, window_date, daily_count, consecutive_failures,
                        backoff_failures, circuit_open_until, backoff_until, alert_sent,
                        last_success_at, last_failure_at, last_error, updated_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(merchant_id) DO UPDATE SET
                        window_date = excluded.window_date,
                        daily_count = excluded.daily_count,
                        consecutive_failures = excluded.consecutive_failures,
                        backoff_failures = excluded.backoff_failures,
                        circuit_open_until = excluded.circuit_open_until,
                        backoff_until = excluded.backoff_until,
                        alert_sent = excluded.alert_sent,
                        last_success_at = excluded.last_success_at,
                        last_failure_at = excluded.last_failure_at,
                        last_error = excluded.last_error,
                        updated_at = excluded.updated_at
                    """,
                    (
                        state.merchant_id,
                        state.window_date,
                        state.daily_count,
                        state.consecutive_failures,
                        state.backoff_failures,
                        (
                            _format_ts(state.circuit_open_until)
                            if state.circuit_open_until is not None
                            else None
                        ),
                        (
                            _format_ts(state.backoff_until)
                            if state.backoff_until is not None
                            else None
                        ),
                        1 if state.alert_sent else 0,
                        (
                            _format_ts(state.last_success_at)
                            if state.last_success_at is not None
                            else None
                        ),
                        (
                            _format_ts(state.last_failure_at)
                            if state.last_failure_at is not None
                            else None
                        ),
                        redact_text(state.last_error) if state.last_error else None,
                        updated,
                    ),
                )

    # ------------------------------------------------------------------
    # Cache entries persistence
    # ------------------------------------------------------------------

    def get_cache_entry(self, cache_key: str) -> CacheEntryRecord | None:
        """Fetch a persisted cache entry by its canonical key."""
        with self._lock:
            conn = self._connect()
            row = conn.execute(
                """
                SELECT cache_key, merchant_id, kind, query_key, address_hash,
                       region, value_json, created_at, expires_at
                FROM cache_entries
                WHERE cache_key = ?
                """,
                (cache_key,),
            ).fetchone()
            if row is None:
                return None
            return CacheEntryRecord(
                cache_key=str(row["cache_key"]),
                merchant_id=str(row["merchant_id"]),
                kind=str(row["kind"]),
                query_key=str(row["query_key"]),
                address_hash=str(row["address_hash"]),
                region=str(row["region"]),
                value_json=str(row["value_json"]),
                created_at=float(row["created_at"]),
                expires_at=float(row["expires_at"]),
            )

    def upsert_cache_entry(self, entry: CacheEntryRecord) -> None:
        """Insert or update a persisted cache entry."""
        with self._lock:
            conn = self._connect()
            with conn:
                conn.execute(
                    """
                    INSERT INTO cache_entries (
                        cache_key, merchant_id, kind, query_key, address_hash,
                        region, value_json, created_at, expires_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(cache_key) DO UPDATE SET
                        value_json = excluded.value_json,
                        created_at = excluded.created_at,
                        expires_at = excluded.expires_at
                    """,
                    (
                        entry.cache_key,
                        entry.merchant_id,
                        entry.kind,
                        entry.query_key,
                        entry.address_hash,
                        entry.region,
                        entry.value_json,
                        entry.created_at,
                        entry.expires_at,
                    ),
                )

    def delete_cache_entry(self, cache_key: str) -> None:
        """Delete a persisted cache entry by key."""
        with self._lock:
            conn = self._connect()
            with conn:
                conn.execute("DELETE FROM cache_entries WHERE cache_key = ?", (cache_key,))

    def delete_expired_cache_entries(self, now_epoch: float) -> int:
        """Delete all expired cache entries and return count deleted."""
        with self._lock:
            conn = self._connect()
            with conn:
                cursor = conn.execute(
                    "DELETE FROM cache_entries WHERE expires_at <= ?",
                    (now_epoch,),
                )
                return cursor.rowcount

    def clear_cache_entries(self, merchant_id: str | None = None) -> None:
        """Clear persisted cache entries (all or for one merchant)."""
        with self._lock:
            conn = self._connect()
            with conn:
                if merchant_id is not None:
                    conn.execute(
                        "DELETE FROM cache_entries WHERE merchant_id = ?",
                        (merchant_id,),
                    )
                else:
                    conn.execute("DELETE FROM cache_entries")

    # ------------------------------------------------------------------
    # Async wrappers (NFR-3: never block the HA event loop)
    # ------------------------------------------------------------------

    async def async_initialize(self) -> int:
        """Async wrapper for initialize()."""
        return await asyncio.to_thread(self.initialize)

    async def async_close(self) -> None:
        """Async wrapper for close()."""
        await asyncio.to_thread(self.close)

    async def async_upsert_merchant(self, merchant: Merchant) -> None:
        """Async wrapper for upsert_merchant()."""
        await asyncio.to_thread(self.upsert_merchant, merchant)

    async def async_get_merchant(self, merchant_id: str) -> Merchant | None:
        """Async wrapper for get_merchant()."""
        return await asyncio.to_thread(self.get_merchant, merchant_id)

    async def async_list_merchants(self, *, enabled_only: bool = False) -> list[Merchant]:
        """Async wrapper for list_merchants()."""
        return await asyncio.to_thread(self.list_merchants, enabled_only=enabled_only)

    async def async_upsert_sku(
        self,
        merchant_id: str,
        sku: str,
        name: str,
        *,
        ean: str | None = None,
        brand: str | None = None,
        pack_qty: float | None = None,
        pack_unit: str | None = None,
        url: str | None = None,
        seen_at: datetime | None = None,
    ) -> int:
        """Async wrapper for upsert_sku()."""
        return await asyncio.to_thread(
            self.upsert_sku,
            merchant_id,
            sku,
            name,
            ean=ean,
            brand=brand,
            pack_qty=pack_qty,
            pack_unit=pack_unit,
            url=url,
            seen_at=seen_at,
        )

    async def async_record_price_obs(
        self,
        sku_id: int,
        *,
        price: Money,
        ts: datetime | None = None,
        list_price: Money | None = None,
        promo: bool = False,
        unit_price_norm: Money | None = None,
        norm_unit: NormUnit | None = None,
        available: bool = True,
        deliverable: bool = True,
        source: str = "search",
    ) -> int | None:
        """Async wrapper for record_price_obs()."""
        return await asyncio.to_thread(
            self.record_price_obs,
            sku_id,
            price=price,
            ts=ts,
            list_price=list_price,
            promo=promo,
            unit_price_norm=unit_price_norm,
            norm_unit=norm_unit,
            available=available,
            deliverable=deliverable,
            source=source,
        )

    async def async_record_offer(
        self,
        offer: Offer,
        *,
        available: bool = True,
        deliverable: bool = True,
        source: str = "search",
    ) -> tuple[int, int | None]:
        """Async wrapper for record_offer()."""
        return await asyncio.to_thread(
            self.record_offer,
            offer,
            available=available,
            deliverable=deliverable,
            source=source,
        )

    async def async_get_price_history(
        self,
        sku_id: int,
        *,
        since: datetime | None = None,
        until: datetime | None = None,
        limit: int | None = None,
    ) -> list[PriceObservation]:
        """Async wrapper for get_price_history()."""
        return await asyncio.to_thread(
            self.get_price_history,
            sku_id,
            since=since,
            until=until,
            limit=limit,
        )

    async def async_get_price_stats(
        self,
        sku_id: int,
        *,
        now: datetime | None = None,
        window_days: int = 90,
    ) -> PriceStats | None:
        """Async wrapper for get_price_stats()."""
        return await asyncio.to_thread(
            self.get_price_stats,
            sku_id,
            now=now,
            window_days=window_days,
        )

    async def async_get_product_price_comparison(
        self,
        grocy_product_id: int,
    ) -> list[ProductComparisonEntry]:
        """Async wrapper for get_product_price_comparison()."""
        return await asyncio.to_thread(
            self.get_product_price_comparison,
            grocy_product_id,
        )

    async def async_record_shipping_obs(self, quote: ShippingQuote) -> int:
        """Async wrapper for record_shipping_obs()."""
        return await asyncio.to_thread(self.record_shipping_obs, quote)

    async def async_get_shipping_history(
        self,
        merchant_id: str,
        *,
        since: datetime | None = None,
        limit: int = 100,
    ) -> list[ShippingQuote]:
        """Async wrapper for get_shipping_history()."""
        return await asyncio.to_thread(
            self.get_shipping_history,
            merchant_id,
            since=since,
            limit=limit,
        )

    async def async_upsert_sku_map(
        self,
        grocy_product_id: int,
        merchant_id: str,
        sku_id: int,
        *,
        level: MatchLevel,
        confirmed_by: str,
        confirmed_at: datetime | None = None,
        active: bool = True,
    ) -> int:
        """Async wrapper for upsert_sku_map()."""
        return await asyncio.to_thread(
            self.upsert_sku_map,
            grocy_product_id,
            merchant_id,
            sku_id,
            level=level,
            confirmed_by=confirmed_by,
            confirmed_at=confirmed_at,
            active=active,
        )

    async def async_get_sku_map(
        self,
        grocy_product_id: int,
        merchant_id: str,
        *,
        active_only: bool = True,
    ) -> SkuMapEntry | None:
        """Async wrapper for get_sku_map()."""
        return await asyncio.to_thread(
            self.get_sku_map,
            grocy_product_id,
            merchant_id,
            active_only=active_only,
        )

    async def async_get_sku_maps_for_product(
        self,
        grocy_product_id: int,
        *,
        active_only: bool = True,
    ) -> list[SkuMapEntry]:
        """Async wrapper for get_sku_maps_for_product()."""
        return await asyncio.to_thread(
            self.get_sku_maps_for_product,
            grocy_product_id,
            active_only=active_only,
        )

    async def async_record_order(self, order: Order) -> int:
        """Async wrapper for record_order()."""
        return await asyncio.to_thread(self.record_order, order)

    async def async_get_orders(
        self,
        merchant_id: str | None = None,
        *,
        since: datetime | None = None,
        limit: int = 100,
    ) -> list[Order]:
        """Async wrapper for get_orders()."""
        return await asyncio.to_thread(
            self.get_orders,
            merchant_id,
            since=since,
            limit=limit,
        )

    async def async_save_quote(
        self,
        quote_id: str,
        request_payload: Mapping[str, Any] | Sequence[Any] | str,
        plan: PurchasePlan,
        *,
        status: str = "proposed",
        created_at: datetime | None = None,
    ) -> None:
        """Async wrapper for save_quote()."""
        await asyncio.to_thread(
            self.save_quote,
            quote_id,
            request_payload,
            plan,
            status=status,
            created_at=created_at,
        )

    async def async_get_quote(self, quote_id: str) -> QuoteRecord | None:
        """Async wrapper for get_quote()."""
        return await asyncio.to_thread(self.get_quote, quote_id)

    async def async_list_quotes(self, *, limit: int = 50) -> list[QuoteRecord]:
        """Async wrapper for list_quotes()."""
        return await asyncio.to_thread(self.list_quotes, limit=limit)

    async def async_save_quote_metadata(
        self,
        quote_id: str,
        *,
        availabilities: Sequence[Availability] = (),
        shipping_quotes: Sequence[ShippingQuote] = (),
        cart_policies: Mapping[str, CartPolicyChoice] | None = None,
        approval: PlanApproval | None = None,
        updated_at: datetime | None = None,
    ) -> None:
        """Async wrapper for save_quote_metadata()."""
        await asyncio.to_thread(
            self.save_quote_metadata,
            quote_id,
            availabilities=availabilities,
            shipping_quotes=shipping_quotes,
            cart_policies=cart_policies,
            approval=approval,
            updated_at=updated_at,
        )

    async def async_save_quote_approval(
        self,
        quote_id: str,
        approval: PlanApproval,
        *,
        updated_at: datetime | None = None,
    ) -> None:
        """Async wrapper for save_quote_approval()."""
        await asyncio.to_thread(
            self.save_quote_approval,
            quote_id,
            approval,
            updated_at=updated_at,
        )

    async def async_get_quote_metadata(self, quote_id: str) -> QuoteMetadataRecord | None:
        """Async wrapper for get_quote_metadata()."""
        return await asyncio.to_thread(self.get_quote_metadata, quote_id)

    async def async_save_cart_snapshot(self, snapshot: CartSnapshot) -> int:
        """Async wrapper for save_cart_snapshot()."""
        return await asyncio.to_thread(self.save_cart_snapshot, snapshot)

    async def async_get_latest_cart_snapshot(
        self, merchant_id: str
    ) -> CartSnapshot | None:
        """Async wrapper for get_latest_cart_snapshot()."""
        return await asyncio.to_thread(self.get_latest_cart_snapshot, merchant_id)

    async def async_record_audit(
        self,
        actor: str,
        action: str,
        detail: str = "",
        *,
        ts: datetime | None = None,
    ) -> int:
        """Async wrapper for record_audit()."""
        return await asyncio.to_thread(self.record_audit, actor, action, detail, ts=ts)

    async def async_list_audit_log(
        self,
        *,
        actor: str | None = None,
        action: str | None = None,
        limit: int = 100,
    ) -> list[AuditLogEntry]:
        """Async wrapper for list_audit_log()."""
        return await asyncio.to_thread(
            self.list_audit_log,
            actor=actor,
            action=action,
            limit=limit,
        )

    async def async_get_rate_limit_state(
        self, merchant_id: str
    ) -> RateLimitStateRecord | None:
        """Async wrapper for get_rate_limit_state()."""
        return await asyncio.to_thread(self.get_rate_limit_state, merchant_id)

    async def async_upsert_rate_limit_state(self, state: RateLimitStateRecord) -> None:
        """Async wrapper for upsert_rate_limit_state()."""
        await asyncio.to_thread(self.upsert_rate_limit_state, state)
