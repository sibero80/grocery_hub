"""Unit tests for core/cache.py (§10)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from custom_components.grocery_hub.core.cache import ResponseCache
from custom_components.grocery_hub.core.store import GroceryStore

pytestmark = pytest.mark.unit


class _FakeEpochClock:
    def __init__(self, initial: float = 1_700_000_000.0) -> None:
        self.epoch = initial

    def __call__(self) -> float:
        return self.epoch

    def advance(self, seconds: float) -> None:
        self.epoch += seconds


def test_default_ttls_per_kind() -> None:
    clock = _FakeEpochClock()
    cache = ResponseCache(now=clock)

    cache.set("exito", "search", "leche", [{"sku": "1"}], address_hash="addr1", region="r1")
    cache.set("exito", "availability", "1", {"deliverable": True}, address_hash="addr1")
    cache.set("exito", "shipping", "basket", {"fee": 600_000}, address_hash="addr1")
    cache.set("exito", "orders", "since:2026-01-01", [{"id": "O1"}])

    # After 1h59m: all 4 kinds still valid
    clock.advance(2 * 3600 - 60)
    assert cache.get("exito", "search", "leche", address_hash="addr1", region="r1") is not None
    assert cache.get("exito", "availability", "1", address_hash="addr1") is not None
    assert cache.get("exito", "shipping", "basket", address_hash="addr1") is not None
    assert cache.get("exito", "orders", "since:2026-01-01") is not None

    # Past 2h: availability and shipping expire; search (12h) and orders (24h) remain
    clock.advance(60)
    assert cache.get("exito", "availability", "1", address_hash="addr1") is None
    assert cache.get("exito", "shipping", "basket", address_hash="addr1") is None
    assert cache.get("exito", "search", "leche", address_hash="addr1", region="r1") is not None
    assert cache.get("exito", "orders", "since:2026-01-01") is not None

    # Past 12h: search expires; orders (24h) remains
    clock.advance(10 * 3600)
    assert cache.get("exito", "search", "leche", address_hash="addr1", region="r1") is None
    assert cache.get("exito", "orders", "since:2026-01-01") is not None

    # Past 24h: orders expires
    clock.advance(12 * 3600)
    assert cache.get("exito", "orders", "since:2026-01-01") is None


def test_key_isolation_across_all_dimensions() -> None:
    clock = _FakeEpochClock()
    cache = ResponseCache(now=clock)

    cache.set(
        "exito",
        "search",
        "arroz",
        {"price": 450_000},
        address_hash="medellin_hash",
        region="ANT",
    )

    assert (
        cache.get("exito", "search", "arroz", address_hash="medellin_hash", region="ANT")
        == {"price": 450_000}
    )
    # Changing any single dimension must miss
    assert cache.get("euro", "search", "arroz", address_hash="medellin_hash", region="ANT") is None
    assert (
        cache.get(
            "exito", "availability", "arroz", address_hash="medellin_hash", region="ANT"
        )
        is None
    )
    assert cache.get("exito", "search", "leche", address_hash="medellin_hash", region="ANT") is None
    assert cache.get("exito", "search", "arroz", address_hash="bogota_hash", region="ANT") is None
    assert cache.get("exito", "search", "arroz", address_hash="medellin_hash", region="BOG") is None


def test_returned_values_are_isolated_from_mutation_and_invalidate() -> None:
    clock = _FakeEpochClock()
    cache = ResponseCache(now=clock)

    cache.set("d1", "search", "pan", {"items": [1, 2]})
    val = cache.get("d1", "search", "pan")
    val["items"].append(3)
    assert cache.get("d1", "search", "pan") == {"items": [1, 2]}

    cache.invalidate("d1", "search", "pan")
    assert cache.get("d1", "search", "pan") is None


async def test_sqlite_persistence_and_wall_clock() -> None:
    current_wall = datetime(2026, 12, 1, 10, 0, tzinfo=UTC)

    def wall() -> datetime:
        return current_wall

    with GroceryStore(":memory:") as store:
        cache1 = ResponseCache(store=store, now_wall=wall, ttls={"search": 600.0})
        await cache1.async_set(
            "euro",
            "search",
            "cafe",
            [{"sku": "99", "price": 1_200_000}],
            address_hash="a1",
            region="r1",
        )

        # Fresh ResponseCache backed by same SQLite store loads persisted value
        cache2 = ResponseCache(store=store, now_wall=wall, ttls={"search": 600.0})
        hit = await cache2.async_get(
            "euro",
            "search",
            "cafe",
            address_hash="a1",
            region="r1",
        )
        assert hit == [{"sku": "99", "price": 1_200_000}]

        # Advance past TTL -> expired and pruned
        current_wall = current_wall + timedelta(seconds=601)
        assert (
            await cache2.async_get(
                "euro",
                "search",
                "cafe",
                address_hash="a1",
                region="r1",
            )
            is None
        )
        assert await cache2.async_prune_expired() == 0
