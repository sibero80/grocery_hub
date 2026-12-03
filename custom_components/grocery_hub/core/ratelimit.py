"""Central per-merchant rate limiter, backoff, and circuit breaker (§10, INV-4)."""

from __future__ import annotations

import asyncio
import inspect
import random
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from typing import TYPE_CHECKING, Final, Literal, Protocol
from zoneinfo import ZoneInfo

from .errors import RateLimited
from .store import RateLimitStateRecord

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence

BOGOTA_TZ: Final[ZoneInfo] = ZoneInfo("America/Bogota")

DEFAULT_MIN_INTERVAL_S: Final[float] = 4.0
DEFAULT_JITTER_RATIO: Final[float] = 0.5
DEFAULT_DAILY_CAP: Final[int] = 1000
DEFAULT_INITIAL_BACKOFF_S: Final[float] = 30.0
DEFAULT_MAX_BACKOFF_S: Final[float] = 900.0  # 15 minutes
DEFAULT_CIRCUIT_FAILURE_THRESHOLD: Final[int] = 5
DEFAULT_CIRCUIT_OPEN_DURATION_S: Final[float] = 1800.0  # 30 minutes
DEFAULT_REFRESH_START_HOUR: Final[int] = 1
DEFAULT_REFRESH_END_HOUR: Final[int] = 5

type CircuitState = Literal["closed", "open", "half_open"]
type AlertCallback = Callable[[str, str], Awaitable[None] | None]


class RateLimitStore(Protocol):
    """Minimal persistence protocol required by RateLimiter for SQLite counters."""

    def get_rate_limit_state(self, merchant_id: str) -> RateLimitStateRecord | None: ...

    async def async_get_rate_limit_state(
        self, merchant_id: str
    ) -> RateLimitStateRecord | None: ...

    async def async_upsert_rate_limit_state(
        self, state: RateLimitStateRecord
    ) -> None: ...


@dataclass(frozen=True, slots=True)
class MerchantRateConfig:
    """Per-merchant rate-limiting and circuit-breaker parameters (§10)."""

    min_interval_s: float = DEFAULT_MIN_INTERVAL_S
    jitter_ratio: float = DEFAULT_JITTER_RATIO
    daily_cap: int = DEFAULT_DAILY_CAP
    initial_backoff_s: float = DEFAULT_INITIAL_BACKOFF_S
    max_backoff_s: float = DEFAULT_MAX_BACKOFF_S
    circuit_failure_threshold: int = DEFAULT_CIRCUIT_FAILURE_THRESHOLD
    circuit_open_duration_s: float = DEFAULT_CIRCUIT_OPEN_DURATION_S

    def __post_init__(self) -> None:
        if self.min_interval_s < 0:
            raise ValueError("min_interval_s must be >= 0")
        if not 0.0 <= self.jitter_ratio <= 1.0:
            raise ValueError("jitter_ratio must be in [0.0, 1.0]")
        if self.daily_cap <= 0:
            raise ValueError("daily_cap must be > 0")
        if self.initial_backoff_s <= 0 or self.max_backoff_s < self.initial_backoff_s:
            raise ValueError("Invalid backoff configuration")
        if self.circuit_failure_threshold <= 0:
            raise ValueError("circuit_failure_threshold must be > 0")
        if self.circuit_open_duration_s <= 0:
            raise ValueError("circuit_open_duration_s must be > 0")


@dataclass(frozen=True, slots=True)
class MerchantBudgetStatus:
    """Observable per-merchant rate limiter snapshot for HA diagnostic sensors (§10, §14)."""

    merchant_id: str
    daily_count: int
    daily_cap: int
    daily_remaining: int
    window_date: str
    consecutive_failures: int
    circuit_state: CircuitState
    circuit_open_until: datetime | None
    backoff_until: datetime | None
    last_success_at: datetime | None
    last_failure_at: datetime | None
    last_error: str | None
    in_refresh_window: bool


@dataclass(slots=True)
class _MerchantRuntimeState:
    merchant_id: str
    window_date: str
    semaphore: asyncio.Semaphore = field(default_factory=lambda: asyncio.Semaphore(1))
    daily_count: int = 0
    consecutive_failures: int = 0
    backoff_failures: int = 0
    circuit_open_until: datetime | None = None
    backoff_until: datetime | None = None
    alert_sent: bool = False
    last_request_mono: float | None = None
    last_success_at: datetime | None = None
    last_failure_at: datetime | None = None
    last_error: str | None = None


def _utc_now() -> datetime:
    return datetime.now(tz=UTC)


def _normalize_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _bogota_date_str(now_wall: datetime) -> str:
    return _normalize_utc(now_wall).astimezone(BOGOTA_TZ).date().isoformat()


def _seconds_until_bogota_midnight(now_wall: datetime) -> float:
    local_now = _normalize_utc(now_wall).astimezone(BOGOTA_TZ)
    next_midnight = (local_now + timedelta(days=1)).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    return max(1.0, (next_midnight - local_now).total_seconds())


def is_in_refresh_window(
    now: datetime | None = None,
    *,
    start_hour: int = DEFAULT_REFRESH_START_HOUR,
    end_hour: int = DEFAULT_REFRESH_END_HOUR,
) -> bool:
    """Return True if now falls within 01:00-05:00 America/Bogota scheduled refresh window."""
    current = _normalize_utc(now if now is not None else _utc_now())
    local_dt = current.astimezone(BOGOTA_TZ)
    return start_hour <= local_dt.hour < end_hour


def parse_retry_after(
    header_value: str | float | int | None,
    *,
    now_wall: datetime,
) -> float | None:
    """Parse HTTP Retry-After (numeric seconds or IMF-fixdate) into non-negative seconds."""
    if header_value is None:
        return None
    if isinstance(header_value, bool):
        return None
    if isinstance(header_value, int | float):
        return max(0.0, float(header_value))

    raw = header_value.strip()
    if not raw:
        return None
    try:
        return max(0.0, float(raw))
    except ValueError:
        pass

    try:
        parsed_dt = parsedate_to_datetime(raw)
    except (TypeError, ValueError):
        return None
    target_utc = _normalize_utc(parsed_dt)
    current_utc = _normalize_utc(now_wall)
    return max(0.0, (target_utc - current_utc).total_seconds())


class RateLimiter:
    """Central non-bypassable per-merchant rate limiter (INV-4, §10)."""

    def __init__(
        self,
        *,
        default_config: MerchantRateConfig | None = None,
        merchant_configs: Mapping[str, MerchantRateConfig] | None = None,
        store: RateLimitStore | None = None,
        on_circuit_open: AlertCallback | None = None,
        now_monotonic: Callable[[], float] | None = None,
        now_wall: Callable[[], datetime] | None = None,
        sleep: Callable[[float], Awaitable[None]] | None = None,
        rng: random.Random | None = None,
    ) -> None:
        self._default_config = default_config or MerchantRateConfig()
        self._merchant_configs: dict[str, MerchantRateConfig] = (
            dict(merchant_configs) if merchant_configs else {}
        )
        self._store = store
        self._on_circuit_open = on_circuit_open
        self._now_monotonic = now_monotonic or time.monotonic
        self._now_wall = now_wall or _utc_now
        self._sleep = sleep or asyncio.sleep
        self._rng = rng or random.Random()  # noqa: S311
        self._states: dict[str, _MerchantRuntimeState] = {}

    def set_merchant_config(self, merchant_id: str, config: MerchantRateConfig) -> None:
        """Register or update rate-limit configuration for a merchant."""
        self._merchant_configs[merchant_id] = config

    def get_config(self, merchant_id: str) -> MerchantRateConfig:
        """Return active MerchantRateConfig for merchant_id."""
        return self._merchant_configs.get(merchant_id, self._default_config)

    async def _get_or_load_state(self, merchant_id: str) -> _MerchantRuntimeState:
        state = self._states.get(merchant_id)
        if state is not None:
            return state

        now_wall = _normalize_utc(self._now_wall())
        today_bogota = _bogota_date_str(now_wall)
        if self._store is not None:
            persisted = await self._store.async_get_rate_limit_state(merchant_id)
            if persisted is not None:
                state = _MerchantRuntimeState(
                    merchant_id=merchant_id,
                    window_date=persisted.window_date,
                    daily_count=persisted.daily_count,
                    consecutive_failures=persisted.consecutive_failures,
                    backoff_failures=persisted.backoff_failures,
                    circuit_open_until=persisted.circuit_open_until,
                    backoff_until=persisted.backoff_until,
                    alert_sent=persisted.alert_sent,
                    last_success_at=persisted.last_success_at,
                    last_failure_at=persisted.last_failure_at,
                    last_error=persisted.last_error,
                )
            else:
                state = _MerchantRuntimeState(
                    merchant_id=merchant_id,
                    window_date=today_bogota,
                )
        else:
            state = _MerchantRuntimeState(
                merchant_id=merchant_id,
                window_date=today_bogota,
            )

        # Avoid overwriting if another coroutine loaded concurrently
        existing = self._states.get(merchant_id)
        if existing is not None:
            return existing
        self._states[merchant_id] = state
        return state

    def _rollover_if_new_bogota_day(
        self,
        state: _MerchantRuntimeState,
        now_wall: datetime,
    ) -> bool:
        today_bogota = _bogota_date_str(now_wall)
        if state.window_date != today_bogota:
            state.window_date = today_bogota
            state.daily_count = 0
            return True
        return False

    async def _persist_state(
        self,
        state: _MerchantRuntimeState,
        now_wall: datetime,
    ) -> None:
        if self._store is None:
            return
        record = RateLimitStateRecord(
            merchant_id=state.merchant_id,
            window_date=state.window_date,
            daily_count=state.daily_count,
            consecutive_failures=state.consecutive_failures,
            backoff_failures=state.backoff_failures,
            circuit_open_until=state.circuit_open_until,
            backoff_until=state.backoff_until,
            alert_sent=state.alert_sent,
            last_success_at=state.last_success_at,
            last_failure_at=state.last_failure_at,
            last_error=state.last_error,
            updated_at=now_wall,
        )
        await self._store.async_upsert_rate_limit_state(record)

    async def _open_circuit(
        self,
        state: _MerchantRuntimeState,
        cfg: MerchantRateConfig,
        reason: str,
        now_wall: datetime,
    ) -> None:
        state.circuit_open_until = now_wall + timedelta(
            seconds=cfg.circuit_open_duration_s
        )
        should_alert = not state.alert_sent
        if should_alert:
            state.alert_sent = True
        await self._persist_state(state, now_wall)

        if should_alert and self._on_circuit_open is not None:
            result = self._on_circuit_open(state.merchant_id, reason)
            if inspect.isawaitable(result):
                await result

    @asynccontextmanager
    async def acquire(self, merchant_id: str) -> AsyncIterator[None]:
        """Acquire the per-merchant slot enforcing concurrency=1, interval, cap, and breaker."""
        cfg = self.get_config(merchant_id)
        state = await self._get_or_load_state(merchant_id)

        await state.semaphore.acquire()
        try:
            now_wall = _normalize_utc(self._now_wall())
            rolled = self._rollover_if_new_bogota_day(state, now_wall)
            if rolled:
                await self._persist_state(state, now_wall)

            if state.circuit_open_until is not None and now_wall < state.circuit_open_until:
                remaining = (state.circuit_open_until - now_wall).total_seconds()
                raise RateLimited(
                    f"Circuit breaker open for {merchant_id!r} ({state.last_error or 'failures'})",
                    merchant_id=merchant_id,
                    retry_after_seconds=remaining,
                )

            if state.daily_count >= cfg.daily_cap:
                retry_s = _seconds_until_bogota_midnight(now_wall)
                raise RateLimited(
                    f"Daily request cap ({cfg.daily_cap}) reached for {merchant_id!r}",
                    merchant_id=merchant_id,
                    retry_after_seconds=retry_s,
                )

            backoff_wait = 0.0
            if state.backoff_until is not None and now_wall < state.backoff_until:
                backoff_wait = (state.backoff_until - now_wall).total_seconds()

            interval_wait = 0.0
            if state.last_request_mono is not None and cfg.min_interval_s > 0:
                jitter_factor = self._rng.uniform(
                    1.0 - cfg.jitter_ratio,
                    1.0 + cfg.jitter_ratio,
                )
                target_interval = cfg.min_interval_s * jitter_factor
                elapsed = max(0.0, self._now_monotonic() - state.last_request_mono)
                interval_wait = max(0.0, target_interval - elapsed)

            wait_s = max(backoff_wait, interval_wait)
            if wait_s > 0.0:
                await self._sleep(wait_s)
                now_wall = _normalize_utc(self._now_wall())
                if self._rollover_if_new_bogota_day(state, now_wall):
                    await self._persist_state(state, now_wall)
                if state.daily_count >= cfg.daily_cap:
                    retry_s = _seconds_until_bogota_midnight(now_wall)
                    raise RateLimited(
                        f"Daily request cap ({cfg.daily_cap}) reached for {merchant_id!r}",
                        merchant_id=merchant_id,
                        retry_after_seconds=retry_s,
                    )
                if (
                    state.circuit_open_until is not None
                    and now_wall < state.circuit_open_until
                ):
                    remaining = (state.circuit_open_until - now_wall).total_seconds()
                    raise RateLimited(
                        f"Circuit breaker open for {merchant_id!r}",
                        merchant_id=merchant_id,
                        retry_after_seconds=remaining,
                    )

            state.daily_count += 1
            state.last_request_mono = self._now_monotonic()
            await self._persist_state(state, now_wall)

            try:
                yield
            finally:
                state.last_request_mono = self._now_monotonic()
        finally:
            state.semaphore.release()

    async def record_success(self, merchant_id: str) -> None:
        """Reset failure counters, backoff, and open circuit state after a healthy response."""
        state = await self._get_or_load_state(merchant_id)
        now_wall = _normalize_utc(self._now_wall())
        self._rollover_if_new_bogota_day(state, now_wall)
        state.consecutive_failures = 0
        state.backoff_failures = 0
        state.backoff_until = None
        state.circuit_open_until = None
        state.alert_sent = False
        state.last_success_at = now_wall
        state.last_error = None
        await self._persist_state(state, now_wall)

    async def record_throttle(
        self,
        merchant_id: str,
        *,
        retry_after: str | float | int | None = None,
        reason: str = "http_429_503",
    ) -> float:
        """Record a 429/503 throttle response, apply exponential backoff, and update breaker."""
        cfg = self.get_config(merchant_id)
        state = await self._get_or_load_state(merchant_id)
        now_wall = _normalize_utc(self._now_wall())
        self._rollover_if_new_bogota_day(state, now_wall)

        state.backoff_failures += 1
        state.consecutive_failures += 1
        state.last_failure_at = now_wall
        state.last_error = reason

        exp_delay = min(
            cfg.max_backoff_s,
            cfg.initial_backoff_s * float(2.0 ** (state.backoff_failures - 1)),
        )
        parsed_retry = parse_retry_after(retry_after, now_wall=now_wall)
        effective_delay = (
            min(cfg.max_backoff_s, max(exp_delay, parsed_retry))
            if parsed_retry is not None
            else exp_delay
        )
        state.backoff_until = now_wall + timedelta(seconds=effective_delay)

        if state.consecutive_failures >= cfg.circuit_failure_threshold:
            await self._open_circuit(state, cfg, reason, now_wall)
        else:
            await self._persist_state(state, now_wall)
        return effective_delay

    async def record_failure(
        self,
        merchant_id: str,
        *,
        reason: str = "request_failed",
    ) -> int:
        """Record a non-429/503 failure and open the circuit breaker at threshold."""
        cfg = self.get_config(merchant_id)
        state = await self._get_or_load_state(merchant_id)
        now_wall = _normalize_utc(self._now_wall())
        self._rollover_if_new_bogota_day(state, now_wall)

        state.consecutive_failures += 1
        state.last_failure_at = now_wall
        state.last_error = reason

        if state.consecutive_failures >= cfg.circuit_failure_threshold:
            await self._open_circuit(state, cfg, reason, now_wall)
        else:
            await self._persist_state(state, now_wall)
        return state.consecutive_failures

    async def trip_circuit_breaker(
        self,
        merchant_id: str,
        *,
        reason: str = "waf_challenge",
    ) -> None:
        """Immediately open the circuit breaker (e.g. Cloudflare 403 challenge, §10/§19)."""
        cfg = self.get_config(merchant_id)
        state = await self._get_or_load_state(merchant_id)
        now_wall = _normalize_utc(self._now_wall())
        self._rollover_if_new_bogota_day(state, now_wall)

        state.consecutive_failures = max(
            state.consecutive_failures,
            cfg.circuit_failure_threshold,
        )
        state.last_failure_at = now_wall
        state.last_error = reason
        await self._open_circuit(state, cfg, reason, now_wall)

    async def async_warm_merchants(self, merchant_ids: Sequence[str]) -> None:
        """Preload persisted rate-limit state off the event loop before sync reads."""
        for merchant_id in merchant_ids:
            await self._get_or_load_state(merchant_id)

    async def async_get_merchant_budget_status(self, merchant_id: str) -> MerchantBudgetStatus:
        """Return budget status after loading persisted state without blocking."""
        await self._get_or_load_state(merchant_id)
        return self.get_merchant_budget_status(merchant_id)

    def get_merchant_budget_status(self, merchant_id: str) -> MerchantBudgetStatus:
        """Return synchronous status snapshot for HA diagnostic sensors."""
        cfg = self.get_config(merchant_id)
        now_wall = _normalize_utc(self._now_wall())
        today_bogota = _bogota_date_str(now_wall)

        state = self._states.get(merchant_id)
        if state is None and self._store is not None:
            persisted = self._store.get_rate_limit_state(merchant_id)
            if persisted is not None:
                state = _MerchantRuntimeState(
                    merchant_id=merchant_id,
                    window_date=persisted.window_date,
                    daily_count=persisted.daily_count,
                    consecutive_failures=persisted.consecutive_failures,
                    backoff_failures=persisted.backoff_failures,
                    circuit_open_until=persisted.circuit_open_until,
                    backoff_until=persisted.backoff_until,
                    alert_sent=persisted.alert_sent,
                    last_success_at=persisted.last_success_at,
                    last_failure_at=persisted.last_failure_at,
                    last_error=persisted.last_error,
                )
                self._states[merchant_id] = state

        if state is None:
            return MerchantBudgetStatus(
                merchant_id=merchant_id,
                daily_count=0,
                daily_cap=cfg.daily_cap,
                daily_remaining=cfg.daily_cap,
                window_date=today_bogota,
                consecutive_failures=0,
                circuit_state="closed",
                circuit_open_until=None,
                backoff_until=None,
                last_success_at=None,
                last_failure_at=None,
                last_error=None,
                in_refresh_window=is_in_refresh_window(now_wall),
            )

        daily_count = state.daily_count if state.window_date == today_bogota else 0
        window_date = today_bogota
        circuit_state: CircuitState = "closed"
        if state.circuit_open_until is not None:
            circuit_state = (
                "open" if now_wall < state.circuit_open_until else "half_open"
            )

        backoff_until = (
            state.backoff_until
            if state.backoff_until is not None and now_wall < state.backoff_until
            else None
        )
        return MerchantBudgetStatus(
            merchant_id=merchant_id,
            daily_count=daily_count,
            daily_cap=cfg.daily_cap,
            daily_remaining=max(0, cfg.daily_cap - daily_count),
            window_date=window_date,
            consecutive_failures=state.consecutive_failures,
            circuit_state=circuit_state,
            circuit_open_until=(
                state.circuit_open_until if circuit_state == "open" else None
            ),
            backoff_until=backoff_until,
            last_success_at=state.last_success_at,
            last_failure_at=state.last_failure_at,
            last_error=state.last_error,
            in_refresh_window=is_in_refresh_window(now_wall),
        )

    def get_all_budget_statuses(self) -> dict[str, MerchantBudgetStatus]:
        """Return budget statuses for all tracked or configured merchants."""
        merchant_ids = sorted(set(self._states) | set(self._merchant_configs))
        return {mid: self.get_merchant_budget_status(mid) for mid in merchant_ids}
