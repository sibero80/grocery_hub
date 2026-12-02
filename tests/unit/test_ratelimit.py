"""Unit tests for core/ratelimit.py (§10, AC-6, INV-4)."""

from __future__ import annotations

import asyncio
import random
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import pytest
from custom_components.grocery_hub.core.errors import RateLimited
from custom_components.grocery_hub.core.ratelimit import (
    BOGOTA_TZ,
    MerchantRateConfig,
    RateLimiter,
    is_in_refresh_window,
    parse_retry_after,
)
from custom_components.grocery_hub.core.store import GroceryStore

if TYPE_CHECKING:
    from pathlib import Path

pytestmark = pytest.mark.unit


class FakeClock:
    """Deterministic fake monotonic + wall clock with instant async sleep."""

    def __init__(self, start_wall: datetime) -> None:
        self._wall = start_wall
        self._mono = 1000.0
        self.sleeps: list[float] = []

    def now_monotonic(self) -> float:
        return self._mono

    def now_wall(self) -> datetime:
        return self._wall

    def advance(self, seconds: float) -> None:
        self._mono += seconds
        self._wall += timedelta(seconds=seconds)

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.advance(seconds)
        await asyncio.sleep(0)


async def test_ac6_200_request_synthetic_run_rate_and_daily_cap(tmp_path: Path) -> None:
    """AC-6: 200-request synthetic run obeys min interval ±50% jitter and daily cap."""
    # Start at 06:00 Bogota time (11:00 UTC) so all 200 requests stay on same local day
    start_wall = datetime(2026, 12, 1, 11, 0, 0, tzinfo=UTC)
    clock = FakeClock(start_wall)

    with GroceryStore(tmp_path / "ratelimit.db") as store:
        limiter = RateLimiter(
            default_config=MerchantRateConfig(
                min_interval_s=4.0,
                jitter_ratio=0.5,
                daily_cap=200,
            ),
            store=store,
            now_monotonic=clock.now_monotonic,
            now_wall=clock.now_wall,
            sleep=clock.sleep,
            rng=random.Random(42),  # noqa: S311
        )

        timestamps: list[float] = []
        for _ in range(200):
            async with limiter.acquire("exito"):
                timestamps.append(clock.now_monotonic())

        assert len(timestamps) == 200
        deltas = [timestamps[i] - timestamps[i - 1] for i in range(1, len(timestamps))]
        assert all(2.0 - 1e-9 <= d <= 6.0 + 1e-9 for d in deltas)
        # Jitter actually varied intervals across the 200 requests
        assert min(deltas) < 3.0
        assert max(deltas) > 5.0

        # 201st request on the same Bogota day must fail with RateLimited
        with pytest.raises(RateLimited) as exc_info:
            async with limiter.acquire("exito"):
                pass
        assert exc_info.value.merchant_id == "exito"
        assert exc_info.value.retry_after_seconds is not None
        assert exc_info.value.retry_after_seconds > 0

        # Simulate process restart using the same SQLite store: cap remains enforced
        restarted_limiter = RateLimiter(
            default_config=MerchantRateConfig(daily_cap=200),
            store=store,
            now_monotonic=clock.now_monotonic,
            now_wall=clock.now_wall,
            sleep=clock.sleep,
        )
        status = restarted_limiter.get_merchant_budget_status("exito")
        assert status.daily_count == 200
        assert status.daily_remaining == 0
        with pytest.raises(RateLimited):
            async with restarted_limiter.acquire("exito"):
                pass


async def test_bogota_midnight_reset() -> None:
    # 2026-12-01 23:59:00 America/Bogota == 2026-12-02 04:59:00 UTC
    just_before_midnight = datetime(2026, 12, 2, 4, 59, 0, tzinfo=UTC)
    clock = FakeClock(just_before_midnight)
    limiter = RateLimiter(
        default_config=MerchantRateConfig(min_interval_s=0.0, daily_cap=2),
        now_monotonic=clock.now_monotonic,
        now_wall=clock.now_wall,
        sleep=clock.sleep,
    )

    async with limiter.acquire("euro"):
        pass
    async with limiter.acquire("euro"):
        pass
    with pytest.raises(RateLimited):
        async with limiter.acquire("euro"):
            pass

    # Advance 2 minutes -> 2026-12-02 00:01:00 America/Bogota -> cap resets
    clock.advance(120.0)
    status = limiter.get_merchant_budget_status("euro")
    assert status.window_date == "2026-12-02"
    assert status.daily_count == 0
    assert status.daily_remaining == 2

    async with limiter.acquire("euro"):
        pass
    assert limiter.get_merchant_budget_status("euro").daily_count == 1


async def test_concurrency_is_strictly_one_per_merchant() -> None:
    clock = FakeClock(datetime(2026, 12, 1, 12, 0, tzinfo=UTC))
    limiter = RateLimiter(
        default_config=MerchantRateConfig(min_interval_s=4.0, jitter_ratio=0.0),
        now_monotonic=clock.now_monotonic,
        now_wall=clock.now_wall,
        sleep=clock.sleep,
    )

    active = 0
    max_active = 0

    async def worker() -> None:
        nonlocal active, max_active
        async with limiter.acquire("d1"):
            active += 1
            max_active = max(max_active, active)
            await asyncio.sleep(0)
            active -= 1

    await asyncio.gather(*(worker() for _ in range(5)))
    assert max_active == 1


async def test_exponential_backoff_and_retry_after_cap() -> None:
    clock = FakeClock(datetime(2026, 12, 1, 12, 0, tzinfo=UTC))
    limiter = RateLimiter(
        default_config=MerchantRateConfig(
            min_interval_s=1.0,
            jitter_ratio=0.0,
            initial_backoff_s=30.0,
            max_backoff_s=900.0,
            circuit_failure_threshold=10,
        ),
        now_monotonic=clock.now_monotonic,
        now_wall=clock.now_wall,
        sleep=clock.sleep,
    )

    # First 429 without Retry-After -> 30s
    d1 = await limiter.record_throttle("exito")
    assert d1 == 30.0
    # Second 429 -> 60s
    d2 = await limiter.record_throttle("exito")
    assert d2 == 60.0
    # Third 429 with Retry-After: 240 -> honors 240s (> 120s exp)
    d3 = await limiter.record_throttle("exito", retry_after="240")
    assert d3 == 240.0
    # Fourth 429 with absurd Retry-After: 9999 -> capped at 900s (15 min)
    d4 = await limiter.record_throttle("exito", retry_after="9999")
    assert d4 == 900.0

    # HTTP-date Retry-After parsing
    http_date = "Tue, 01 Dec 2026 12:05:00 GMT"
    assert parse_retry_after(http_date, now_wall=clock.now_wall()) == 300.0

    # Acquiring after throttle waits out the active backoff
    clock.sleeps.clear()
    async with limiter.acquire("exito"):
        pass
    assert clock.sleeps == [900.0]

    # Success resets backoff exponent back to 30s
    await limiter.record_success("exito")
    assert await limiter.record_throttle("exito") == 30.0


async def test_circuit_breaker_opens_after_5_failures_and_alerts_once() -> None:
    clock = FakeClock(datetime(2026, 12, 1, 12, 0, tzinfo=UTC))
    alerts: list[tuple[str, str]] = []

    async def on_alert(merchant_id: str, reason: str) -> None:
        alerts.append((merchant_id, reason))

    limiter = RateLimiter(
        default_config=MerchantRateConfig(
            min_interval_s=0.0,
            circuit_failure_threshold=5,
            circuit_open_duration_s=1800.0,
        ),
        on_circuit_open=on_alert,
        now_monotonic=clock.now_monotonic,
        now_wall=clock.now_wall,
        sleep=clock.sleep,
    )

    for idx in range(4):
        count = await limiter.record_failure("vaquita", reason=f"err_{idx}")
        assert count == idx + 1
        assert limiter.get_merchant_budget_status("vaquita").circuit_state == "closed"
    assert alerts == []

    # 5th consecutive failure opens circuit for 30 min and fires single alert
    await limiter.record_failure("vaquita", reason="err_4")
    status = limiter.get_merchant_budget_status("vaquita")
    assert status.circuit_state == "open"
    assert status.consecutive_failures == 5
    assert len(alerts) == 1
    assert alerts[0] == ("vaquita", "err_4")

    # Additional failures or acquires while open do NOT fire duplicate alerts
    await limiter.record_failure("vaquita", reason="err_5")
    with pytest.raises(RateLimited):
        async with limiter.acquire("vaquita"):
            pass
    assert len(alerts) == 1

    # After 30 minutes, circuit transitions to half_open and allows probe -> success closes it
    clock.advance(1800.0)
    assert limiter.get_merchant_budget_status("vaquita").circuit_state == "half_open"
    async with limiter.acquire("vaquita"):
        await limiter.record_success("vaquita")
    assert limiter.get_merchant_budget_status("vaquita").circuit_state == "closed"

    # A new outage episode can alert once again
    await limiter.trip_circuit_breaker("vaquita", reason="cloudflare_challenge")
    assert len(alerts) == 2
    assert alerts[1] == ("vaquita", "cloudflare_challenge")


def test_is_in_refresh_window_bogota() -> None:
    def bogota_dt(hour: int, minute: int) -> datetime:
        return datetime(2026, 12, 1, hour, minute, tzinfo=BOGOTA_TZ).astimezone(UTC)

    assert is_in_refresh_window(bogota_dt(0, 59)) is False
    assert is_in_refresh_window(bogota_dt(1, 0)) is True
    assert is_in_refresh_window(bogota_dt(3, 30)) is True
    assert is_in_refresh_window(bogota_dt(4, 59)) is True
    assert is_in_refresh_window(bogota_dt(5, 0)) is False
