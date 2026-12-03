"""TTL response cache keyed by (merchant_id, kind, query_key, address_hash, region) (§10)."""

from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final, Literal, Protocol

from .store import CacheEntryRecord

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping
    from datetime import datetime

type CacheKind = Literal["search", "availability", "shipping", "orders"] | str

DEFAULT_CACHE_TTLS: Final[dict[str, float]] = {
    "search": 12.0 * 3600.0,
    "availability": 2.0 * 3600.0,
    "shipping": 2.0 * 3600.0,
    "orders": 24.0 * 3600.0,
}
DEFAULT_FALLBACK_TTL_S: Final[float] = 3600.0


class CacheStore(Protocol):
    """Minimal persistence protocol required by SQLite-backed ResponseCache."""

    def get_cache_entry(self, cache_key: str) -> CacheEntryRecord | None: ...

    def upsert_cache_entry(self, entry: CacheEntryRecord) -> None: ...

    def delete_cache_entry(self, cache_key: str) -> None: ...

    def delete_expired_cache_entries(self, now_epoch: float) -> int: ...

    def clear_cache_entries(self, merchant_id: str | None = None) -> None: ...


@dataclass(frozen=True, slots=True)
class CacheKey:
    """Canonical 5-tuple cache key isolating merchant, kind, query, address, and region."""

    merchant_id: str
    kind: str
    query_key: str
    address_hash: str = ""
    region: str = ""

    def __post_init__(self) -> None:
        if not self.merchant_id:
            raise ValueError("CacheKey.merchant_id must be non-empty")
        if not self.kind:
            raise ValueError("CacheKey.kind must be non-empty")

    def as_tuple(self) -> tuple[str, str, str, str, str]:
        """Return the 5-tuple identity."""
        return (
            self.merchant_id,
            self.kind,
            self.query_key,
            self.address_hash,
            self.region,
        )

    def canonical_id(self) -> str:
        """Return a collision-free SHA-256 hex digest for SQLite primary key storage."""
        payload = json.dumps(
            list(self.as_tuple()),
            separators=(",", ":"),
            ensure_ascii=True,
        )
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()


@dataclass(slots=True)
class _MemoryEntry:
    key: CacheKey
    value: Any
    created_at: float
    expires_at: float


class ResponseCache:
    """Deterministic TTL cache with injectable clock and optional SQLite backing."""

    def __init__(
        self,
        *,
        ttls: Mapping[str, float] | None = None,
        default_ttl_s: float = DEFAULT_FALLBACK_TTL_S,
        store: CacheStore | None = None,
        now: Callable[[], float] | None = None,
        now_wall: Callable[[], datetime] | None = None,
    ) -> None:
        if now is not None and now_wall is not None:
            raise ValueError("Specify at most one of 'now' or 'now_wall'")
        self._ttls: dict[str, float] = dict(DEFAULT_CACHE_TTLS)
        if ttls is not None:
            for k, v in ttls.items():
                if v < 0:
                    raise ValueError(f"TTL for {k!r} must be >= 0, got {v}")
                self._ttls[k] = float(v)
        if default_ttl_s < 0:
            raise ValueError(f"default_ttl_s must be >= 0, got {default_ttl_s}")
        self._default_ttl_s = float(default_ttl_s)
        self._store = store
        self._now: Callable[[], float]
        if now_wall is not None:
            wall_fn = now_wall
            self._now = lambda: wall_fn().timestamp()
        elif now is not None:
            self._now = now
        else:
            self._now = time.time
        self._entries: dict[str, _MemoryEntry] = {}

    def ttl_for(self, kind: str) -> float:
        """Return configured TTL in seconds for a cache kind."""
        return self._ttls.get(kind, self._default_ttl_s)

    def _current_epoch(self) -> float:
        return float(self._now())

    @staticmethod
    def make_key(
        merchant_id: str,
        kind: CacheKind,
        query_key: str,
        *,
        address_hash: str = "",
        region: str = "",
    ) -> CacheKey:
        """Construct a normalized CacheKey."""
        return CacheKey(
            merchant_id=merchant_id,
            kind=str(kind),
            query_key=query_key,
            address_hash=address_hash,
            region=region,
        )

    def get(
        self,
        merchant_id: str,
        kind: CacheKind,
        query_key: str,
        *,
        address_hash: str = "",
        region: str = "",
        default: object = None,
    ) -> Any:  # noqa: ANN401
        """Fetch an unexpired cached value, returning default if missing or expired."""
        key = self.make_key(
            merchant_id,
            kind,
            query_key,
            address_hash=address_hash,
            region=region,
        )
        cid = key.canonical_id()
        now_epoch = self._current_epoch()

        mem = self._entries.get(cid)
        if mem is not None:
            if mem.expires_at > now_epoch:
                return copy.deepcopy(mem.value)
            del self._entries[cid]
            if self._store is not None:
                self._store.delete_cache_entry(cid)
            return default

        if self._store is not None:
            persisted = self._store.get_cache_entry(cid)
            if persisted is not None:
                if persisted.expires_at > now_epoch:
                    value = json.loads(persisted.value_json)
                    self._entries[cid] = _MemoryEntry(
                        key=key,
                        value=copy.deepcopy(value),
                        created_at=persisted.created_at,
                        expires_at=persisted.expires_at,
                    )
                    return value
                self._store.delete_cache_entry(cid)

        return default

    def set(
        self,
        merchant_id: str,
        kind: CacheKind,
        query_key: str,
        value: object,
        *,
        address_hash: str = "",
        region: str = "",
        ttl_seconds: float | None = None,
    ) -> None:
        """Store a value under the 5-tuple key with configured or overridden TTL."""
        key = self.make_key(
            merchant_id,
            kind,
            query_key,
            address_hash=address_hash,
            region=region,
        )
        ttl = self.ttl_for(key.kind) if ttl_seconds is None else float(ttl_seconds)
        if ttl <= 0:
            self.invalidate(
                merchant_id,
                kind,
                query_key,
                address_hash=address_hash,
                region=region,
            )
            return

        now_epoch = self._current_epoch()
        expires_at = now_epoch + ttl
        cid = key.canonical_id()
        cloned = copy.deepcopy(value)
        self._entries[cid] = _MemoryEntry(
            key=key,
            value=cloned,
            created_at=now_epoch,
            expires_at=expires_at,
        )
        if self._store is not None:
            value_json = json.dumps(cloned, sort_keys=True, ensure_ascii=False)
            self._store.upsert_cache_entry(
                CacheEntryRecord(
                    cache_key=cid,
                    merchant_id=key.merchant_id,
                    kind=key.kind,
                    query_key=key.query_key,
                    address_hash=key.address_hash,
                    region=key.region,
                    value_json=value_json,
                    created_at=now_epoch,
                    expires_at=expires_at,
                )
            )

    async def aget(
        self,
        merchant_id: str,
        kind: CacheKind,
        query_key: str,
        *,
        address_hash: str = "",
        region: str = "",
        default: object = None,
    ) -> Any:  # noqa: ANN401
        """Async wrapper for :meth:`get` that offloads SQLite lookups."""
        return await asyncio.to_thread(
            self.get,
            merchant_id,
            kind,
            query_key,
            address_hash=address_hash,
            region=region,
            default=default,
        )

    async def aset(
        self,
        merchant_id: str,
        kind: CacheKind,
        query_key: str,
        value: object,
        *,
        address_hash: str = "",
        region: str = "",
        ttl_seconds: float | None = None,
    ) -> None:
        """Async wrapper for :meth:`set` that offloads SQLite persistence."""
        await asyncio.to_thread(
            self.set,
            merchant_id,
            kind,
            query_key,
            value,
            address_hash=address_hash,
            region=region,
            ttl_seconds=ttl_seconds,
        )

    def invalidate(
        self,
        merchant_id: str,
        kind: CacheKind,
        query_key: str,
        *,
        address_hash: str = "",
        region: str = "",
    ) -> None:
        """Remove a specific entry from memory and SQLite store."""
        cid = self.make_key(
            merchant_id,
            kind,
            query_key,
            address_hash=address_hash,
            region=region,
        ).canonical_id()
        self._entries.pop(cid, None)
        if self._store is not None:
            self._store.delete_cache_entry(cid)

    def prune_expired(self) -> int:
        """Remove all expired entries from memory and SQLite store."""
        now_epoch = self._current_epoch()
        expired_ids = [
            cid for cid, entry in self._entries.items() if entry.expires_at <= now_epoch
        ]
        for cid in expired_ids:
            del self._entries[cid]
        if self._store is not None:
            store_removed = self._store.delete_expired_cache_entries(now_epoch)
            return max(len(expired_ids), store_removed)
        return len(expired_ids)

    def clear(self, merchant_id: str | None = None) -> None:
        """Clear cached entries (all or scoped to merchant_id)."""
        if merchant_id is None:
            self._entries.clear()
        else:
            to_delete = [
                cid
                for cid, entry in self._entries.items()
                if entry.key.merchant_id == merchant_id
            ]
            for cid in to_delete:
                del self._entries[cid]
        if self._store is not None:
            self._store.clear_cache_entries(merchant_id)

    def __len__(self) -> int:
        return len(self._entries)

    async def async_get(
        self,
        merchant_id: str,
        kind: CacheKind,
        query_key: str,
        *,
        address_hash: str = "",
        region: str = "",
        default: object = None,
    ) -> Any:  # noqa: ANN401
        """Non-blocking wrapper for get() (offloads SQLite IO when store is set)."""
        if self._store is None:
            return self.get(
                merchant_id,
                kind,
                query_key,
                address_hash=address_hash,
                region=region,
                default=default,
            )
        return await asyncio.to_thread(
            self.get,
            merchant_id,
            kind,
            query_key,
            address_hash=address_hash,
            region=region,
            default=default,
        )

    async def async_set(
        self,
        merchant_id: str,
        kind: CacheKind,
        query_key: str,
        value: object,
        *,
        address_hash: str = "",
        region: str = "",
        ttl_seconds: float | None = None,
    ) -> None:
        """Non-blocking wrapper for set()."""
        if self._store is None:
            self.set(
                merchant_id,
                kind,
                query_key,
                value,
                address_hash=address_hash,
                region=region,
                ttl_seconds=ttl_seconds,
            )
            return
        await asyncio.to_thread(
            self.set,
            merchant_id,
            kind,
            query_key,
            value,
            address_hash=address_hash,
            region=region,
            ttl_seconds=ttl_seconds,
        )

    async def async_invalidate(
        self,
        merchant_id: str,
        kind: CacheKind,
        query_key: str,
        *,
        address_hash: str = "",
        region: str = "",
    ) -> None:
        """Non-blocking wrapper for invalidate()."""
        if self._store is None:
            self.invalidate(
                merchant_id,
                kind,
                query_key,
                address_hash=address_hash,
                region=region,
            )
            return
        await asyncio.to_thread(
            self.invalidate,
            merchant_id,
            kind,
            query_key,
            address_hash=address_hash,
            region=region,
        )

    async def async_prune_expired(self) -> int:
        """Non-blocking wrapper for prune_expired()."""
        if self._store is None:
            return self.prune_expired()
        return await asyncio.to_thread(self.prune_expired)

    async def async_clear(self, merchant_id: str | None = None) -> None:
        """Non-blocking wrapper for clear()."""
        if self._store is None:
            self.clear(merchant_id)
            return
        await asyncio.to_thread(self.clear, merchant_id)
