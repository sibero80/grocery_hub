"""Typed async Grocy REST client with owner-confirmed writes (§11, INV-3)."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Final, Protocol, runtime_checkable

import aiohttp

from .dialog import UserDialogChannel
from .errors import AuthError, GroceryHubError, ParseError, RateLimited, Unavailable
from .models import Option
from .secrets import RedactedSecret, redact_text

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

_LOGGER = logging.getLogger(__name__)

DEFAULT_GROCY_BASE_URL: Final[str] = "http://a0d7b954-grocy"

GROCERY_HUB_USERFIELDS: Final[tuple[tuple[str, str, str], ...]] = (
    ("brand", "Brand", "text-single-line"),
    ("variant", "Variant", "text-single-line"),
    ("size_text", "Size", "text-single-line"),
    ("preferred_merchants", "Preferred Merchants", "text-single-line"),
    ("allow_substitutes", "Allow Substitutes", "checkbox"),
    ("watch_price", "Watch Price", "checkbox"),
    ("brand_policy", "Brand Policy", "preset-list"),
    ("required_attributes", "Required Attributes", "text-single-line"),
)

GROCERY_HUB_USERFIELD_CONFIGS: Final[Mapping[str, str]] = MappingProxyType(
    {"brand_policy": "brand_agnostic\nbrand_preferred\nbrand_locked"}
)


@runtime_checkable
class GrocyHttpResponse(Protocol):
    """Minimal async HTTP response surface for GrocyClient transports."""

    @property
    def status(self) -> int:
        """HTTP status code."""
        ...

    @property
    def headers(self) -> Mapping[str, str]:
        """Response headers."""
        ...

    async def text(self) -> str:
        """Read response body as UTF-8 text."""
        ...

    async def json(self) -> Any:  # noqa: ANN401
        """Decode response body as JSON."""
        ...


@runtime_checkable
class GrocyTransport(Protocol):
    """Injectable async HTTP transport for GrocyClient."""

    async def request(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        json_body: Any = None,  # noqa: ANN401
    ) -> GrocyHttpResponse:
        """Execute an HTTP request against Grocy."""
        ...


class _AiohttpResponseAdapter:
    """Wraps a buffered aiohttp response for GrocyTransport."""

    def __init__(self, status: int, headers: Mapping[str, str], body_bytes: bytes) -> None:
        self._status = status
        self._headers = headers
        self._body_bytes = body_bytes

    @property
    def status(self) -> int:
        return self._status

    @property
    def headers(self) -> Mapping[str, str]:
        return self._headers

    async def text(self) -> str:
        return self._body_bytes.decode("utf-8", errors="replace")

    async def json(self) -> Any:  # noqa: ANN401
        return json.loads(self._body_bytes.decode("utf-8"))


class _AiohttpGrocyTransport:
    """Default aiohttp-backed transport for GrocyClient."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        *,
        verify_ssl: bool = True,
        timeout_s: float = 15.0,
    ) -> None:
        self._session = session
        self._verify_ssl = verify_ssl
        self._timeout = aiohttp.ClientTimeout(total=timeout_s)

    async def request(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        json_body: Any = None,  # noqa: ANN401
    ) -> GrocyHttpResponse:
        async with self._session.request(
            method,
            url,
            headers=dict(headers) if headers is not None else None,
            json=json_body,
            ssl=self._verify_ssl,
            timeout=self._timeout,
        ) as resp:
            body_bytes = await resp.read()
            return _AiohttpResponseAdapter(
                status=resp.status,
                headers=dict(resp.headers),
                body_bytes=body_bytes,
            )


def _to_int(value: Any, *, field_name: str) -> int:  # noqa: ANN401
    if isinstance(value, bool) or not isinstance(value, int):
        if isinstance(value, str) and value.strip().lstrip("-").isdigit():
            return int(value.strip())
        raise ParseError(f"Expected int for {field_name}, got {type(value).__name__}")
    return value


def _to_optional_int(value: Any) -> int | None:  # noqa: ANN401
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.strip().lstrip("-").isdigit():
        return int(value.strip())
    return None


def _to_float(value: Any, *, default: float = 0.0) -> float:  # noqa: ANN401
    if value is None or value == "":
        return default
    if isinstance(value, bool):
        return float(int(value))
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value.strip())
        except ValueError:
            return default
    return default


def _to_optional_float(value: Any) -> float | None:  # noqa: ANN401
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value.strip())
        except ValueError:
            return None
    return None


def _to_bool(value: Any) -> bool:  # noqa: ANN401
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value != 0
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "si", "sí"}
    return False


@dataclass(frozen=True, slots=True)
class GrocyProduct:
    """Normalized Grocy product object."""

    id: int
    name: str
    parent_product_id: int | None = None
    location_id: int | None = None
    product_group_id: int | None = None
    qu_id_purchase: int | None = None
    qu_id_stock: int | None = None
    qu_id_consume: int | None = None
    qu_id_price: int | None = None
    min_stock_amount: float = 0.0
    quick_consume_amount: float = 1.0
    default_best_before_days: int = 0
    userfields: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}))

    @classmethod
    def from_api(cls, data: Mapping[str, Any]) -> GrocyProduct:
        """Construct GrocyProduct from a Grocy /api/objects/products payload."""
        raw_uf = data.get("userfields")
        uf_map: Mapping[str, Any] = (
            MappingProxyType(dict(raw_uf)) if isinstance(raw_uf, Mapping) else MappingProxyType({})
        )
        return cls(
            id=_to_int(data["id"], field_name="product.id"),
            name=str(data["name"]),
            parent_product_id=_to_optional_int(data.get("parent_product_id")),
            location_id=_to_optional_int(data.get("location_id")),
            product_group_id=_to_optional_int(data.get("product_group_id")),
            qu_id_purchase=_to_optional_int(data.get("qu_id_purchase")),
            qu_id_stock=_to_optional_int(data.get("qu_id_stock")),
            qu_id_consume=_to_optional_int(data.get("qu_id_consume")),
            qu_id_price=_to_optional_int(data.get("qu_id_price")),
            min_stock_amount=_to_float(data.get("min_stock_amount"), default=0.0),
            quick_consume_amount=_to_float(data.get("quick_consume_amount"), default=1.0),
            default_best_before_days=_to_optional_int(data.get("default_best_before_days")) or 0,
            userfields=uf_map,
        )


@dataclass(frozen=True, slots=True)
class GrocyProductBarcode:
    """Normalized Grocy product_barcodes entry."""

    id: int
    product_id: int
    barcode: str
    qu_id: int | None = None
    amount: float | None = None
    shopping_location_id: int | None = None
    note: str | None = None

    @classmethod
    def from_api(cls, data: Mapping[str, Any]) -> GrocyProductBarcode:
        """Construct GrocyProductBarcode from Grocy API payload."""
        note_raw = data.get("note")
        return cls(
            id=_to_int(data["id"], field_name="product_barcode.id"),
            product_id=_to_int(data["product_id"], field_name="product_barcode.product_id"),
            barcode=str(data["barcode"]),
            qu_id=_to_optional_int(data.get("qu_id")),
            amount=_to_optional_float(data.get("amount")),
            shopping_location_id=_to_optional_int(data.get("shopping_location_id")),
            note=str(note_raw) if note_raw is not None else None,
        )


@dataclass(frozen=True, slots=True)
class GrocyQuantityUnit:
    """Normalized Grocy quantity unit."""

    id: int
    name: str
    name_plural: str | None = None
    description: str | None = None

    @classmethod
    def from_api(cls, data: Mapping[str, Any]) -> GrocyQuantityUnit:
        """Construct GrocyQuantityUnit from Grocy API payload."""
        plural_raw = data.get("name_plural")
        desc_raw = data.get("description")
        return cls(
            id=_to_int(data["id"], field_name="quantity_unit.id"),
            name=str(data["name"]),
            name_plural=str(plural_raw) if plural_raw is not None else None,
            description=str(desc_raw) if desc_raw is not None else None,
        )


@dataclass(frozen=True, slots=True)
class GrocyStockEntry:
    """Normalized Grocy stock item from /api/stock or /api/objects/stock."""

    product_id: int
    amount: float
    is_open: float = 0.0
    amount_aggregated: float | None = None
    best_before_date: str | None = None

    @classmethod
    def from_api(cls, data: Mapping[str, Any]) -> GrocyStockEntry:
        """Construct GrocyStockEntry from Grocy /api/stock or /api/objects/stock payload."""
        raw_pid = data.get("product_id")
        if raw_pid is None and isinstance(data.get("product"), Mapping):
            raw_pid = data["product"].get("id")
        if raw_pid is None:
            raise ParseError("Stock entry missing product_id")
        bbd = data.get("best_before_date")
        return cls(
            product_id=_to_int(raw_pid, field_name="stock.product_id"),
            amount=_to_float(data.get("amount"), default=0.0),
            is_open=_to_float(data.get("open", data.get("amount_opened")), default=0.0),
            amount_aggregated=_to_optional_float(data.get("amount_aggregated")),
            best_before_date=str(bbd) if bbd is not None else None,
        )


@dataclass(frozen=True, slots=True)
class GrocyShoppingListItem:
    """Normalized Grocy shopping_list row."""

    id: int
    product_id: int | None
    shopping_list_id: int
    amount: float
    note: str | None = None
    done: bool = False
    row_created_timestamp: str | None = None

    @classmethod
    def from_api(cls, data: Mapping[str, Any]) -> GrocyShoppingListItem:
        """Construct GrocyShoppingListItem from Grocy API payload."""
        note_raw = data.get("note")
        ts_raw = data.get("row_created_timestamp")
        return cls(
            id=_to_int(data["id"], field_name="shopping_list.id"),
            product_id=_to_optional_int(data.get("product_id")),
            shopping_list_id=_to_optional_int(data.get("shopping_list_id")) or 1,
            amount=_to_float(data.get("amount"), default=1.0),
            note=str(note_raw) if note_raw is not None else None,
            done=_to_bool(data.get("done", 0)),
            row_created_timestamp=str(ts_raw) if ts_raw is not None else None,
        )


@dataclass(frozen=True, slots=True)
class GrocyProductGroup:
    """Normalized Grocy product_groups row."""

    id: int
    name: str
    description: str | None = None
    userfields: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}))

    @classmethod
    def from_api(cls, data: Mapping[str, Any]) -> GrocyProductGroup:
        """Construct GrocyProductGroup from a Grocy /api/objects/product_groups payload."""
        raw_uf = data.get("userfields")
        uf_map: Mapping[str, Any] = (
            MappingProxyType(dict(raw_uf)) if isinstance(raw_uf, Mapping) else MappingProxyType({})
        )
        desc_raw = data.get("description")
        return cls(
            id=_to_int(data["id"], field_name="product_group.id"),
            name=str(data["name"]),
            description=str(desc_raw) if desc_raw is not None else None,
            userfields=uf_map,
        )


@dataclass(frozen=True, slots=True)
class GrocyUserfieldDefinition:
    """Normalized Grocy userfield definition from /api/objects/userfields."""

    id: int | None
    entity: str
    name: str
    caption: str
    field_type: str

    @classmethod
    def from_api(cls, data: Mapping[str, Any]) -> GrocyUserfieldDefinition:
        """Construct GrocyUserfieldDefinition from Grocy API payload."""
        return cls(
            id=_to_optional_int(data.get("id")),
            entity=str(data["entity"]),
            name=str(data["name"]),
            caption=str(data.get("caption", data["name"])),
            field_type=str(data.get("type", "text-single-line")),
        )


@dataclass(frozen=True, slots=True)
class ProductCreateProposal:
    """Owner-confirmable proposal to create a missing Grocy product (§7, §11)."""

    name: str
    brand: str | None = None
    variant: str | None = None
    size_text: str | None = None
    barcode: str | None = None
    qu_id_purchase: int = 1
    qu_id_stock: int = 1
    location_id: int = 1
    preferred_merchants: tuple[str, ...] = ()
    allow_substitutes: bool = True
    watch_price: bool = False

    def __post_init__(self) -> None:
        if not self.name.strip():
            raise ValueError("ProductCreateProposal.name must be non-empty")


class GrocyClient:
    """Typed async Grocy client with retries, short cache, and owner-confirmed writes."""

    def __init__(
        self,
        *,
        base_url: str = DEFAULT_GROCY_BASE_URL,
        api_key: RedactedSecret,
        transport: GrocyTransport | None = None,
        session: aiohttp.ClientSession | None = None,
        verify_ssl: bool = True,
        timeout_s: float = 15.0,
        max_retries: int = 2,
        retry_base_delay_s: float = 0.5,
        cache_ttl_s: float = 30.0,
        sleep_fn: Callable[[float], Awaitable[None]] = asyncio.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if not isinstance(api_key, RedactedSecret):
            raise TypeError(f"api_key must be RedactedSecret, got {type(api_key).__name__}")
        if not api_key:
            raise ValueError("api_key must be non-empty")
        self._base_url = base_url.rstrip("/")
        self._api_key = api_key
        self._injected_transport = transport
        self._external_session = session
        self._owned_session: aiohttp.ClientSession | None = None
        self._verify_ssl = verify_ssl
        self._timeout_s = timeout_s
        self._max_retries = max_retries
        self._retry_base_delay_s = retry_base_delay_s
        self._cache_ttl_s = cache_ttl_s
        self._sleep_fn = sleep_fn
        self._clock = clock
        self._cache: dict[str, tuple[float, Any]] = {}

    def __repr__(self) -> str:
        return f"<GrocyClient base_url={self._base_url!r} api_key={self._api_key!r}>"

    def _redact(self, text: str) -> str:
        return redact_text(text, (self._api_key,))

    async def _get_transport(self) -> GrocyTransport:
        if self._injected_transport is not None:
            return self._injected_transport
        if self._external_session is not None:
            return _AiohttpGrocyTransport(
                self._external_session,
                verify_ssl=self._verify_ssl,
                timeout_s=self._timeout_s,
            )
        if self._owned_session is None or self._owned_session.closed:
            self._owned_session = aiohttp.ClientSession()
        return _AiohttpGrocyTransport(
            self._owned_session,
            verify_ssl=self._verify_ssl,
            timeout_s=self._timeout_s,
        )

    async def close(self) -> None:
        """Close any internally owned aiohttp session."""
        if self._owned_session is not None and not self._owned_session.closed:
            await self._owned_session.close()
        self._owned_session = None

    async def __aenter__(self) -> GrocyClient:
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.close()

    def invalidate_cache(self, path: str | None = None) -> None:
        """Clear all cached GET responses or a single cached endpoint path."""
        if path is None:
            self._cache.clear()
        else:
            self._cache.pop(path, None)

    def _get_cached(self, path: str) -> Any | None:  # noqa: ANN401
        if self._cache_ttl_s <= 0:
            return None
        entry = self._cache.get(path)
        if entry is None:
            return None
        expires_at, payload = entry
        if self._clock() >= expires_at:
            self._cache.pop(path, None)
            return None
        return payload

    def _set_cached(self, path: str, payload: Any) -> None:  # noqa: ANN401
        if self._cache_ttl_s > 0:
            self._cache[path] = (self._clock() + self._cache_ttl_s, payload)

    async def _request_json(
        self,
        method: str,
        path: str,
        *,
        json_body: Any = None,  # noqa: ANN401
        use_cache: bool = False,
    ) -> Any:  # noqa: ANN401
        normalized_path = path if path.startswith("/") else f"/{path}"
        if method == "GET" and use_cache:
            cached = self._get_cached(normalized_path)
            if cached is not None:
                return cached

        url = f"{self._base_url}{normalized_path}"
        headers = {
            "Accept": "application/json",
            "GROCY-API-KEY": self._api_key.reveal(),
            "Cache-Control": "no-cache",
        }
        if json_body is not None:
            headers["Content-Type"] = "application/json"

        transport = await self._get_transport()
        attempts = self._max_retries + 1
        last_error: GroceryHubError | None = None

        for attempt in range(attempts):
            try:
                resp = await transport.request(
                    method,
                    url,
                    headers=headers,
                    json_body=json_body,
                )
            except (aiohttp.ClientError, TimeoutError, OSError) as exc:
                safe_err = self._redact(str(exc))
                _LOGGER.warning(
                    "Grocy %s %s failed (attempt %d/%d): %s",
                    method,
                    normalized_path,
                    attempt + 1,
                    attempts,
                    safe_err,
                )
                last_error = Unavailable(f"Grocy transport error: {safe_err}")
                if attempt + 1 < attempts:
                    await self._sleep_fn(self._retry_base_delay_s * (2**attempt))
                    continue
                raise last_error from exc

            if resp.status in (401, 403):
                raise AuthError(f"Grocy authentication failed with HTTP {resp.status}")

            if resp.status == 429:
                retry_after = _to_optional_float(resp.headers.get("Retry-After"))
                delay = (
                    retry_after
                    if retry_after is not None and retry_after >= 0
                    else self._retry_base_delay_s * (2**attempt)
                )
                last_error = RateLimited(
                    "Grocy rate limited (HTTP 429)",
                    retry_after_seconds=retry_after,
                )
                if attempt + 1 < attempts:
                    await self._sleep_fn(delay)
                    continue
                raise last_error

            if resp.status >= 500:
                last_error = Unavailable(f"Grocy server error HTTP {resp.status}")
                if attempt + 1 < attempts:
                    await self._sleep_fn(self._retry_base_delay_s * (2**attempt))
                    continue
                raise last_error

            if resp.status >= 400:
                body_text = self._redact(await resp.text())
                raise GroceryHubError(
                    f"Grocy request {method} {normalized_path} failed: HTTP {resp.status}",
                    detail=body_text[:200],
                )

            if resp.status == 204:
                return None

            try:
                payload = await resp.json()
            except (ValueError, TypeError) as exc:
                raw_text = self._redact(await resp.text())
                raise ParseError(
                    f"Invalid JSON from Grocy {normalized_path}: {raw_text[:120]}"
                ) from exc

            if method == "GET" and use_cache:
                self._set_cached(normalized_path, payload)
            return payload

        raise last_error or Unavailable("Grocy request failed")

    async def _get_list(self, path: str, *, use_cache: bool) -> list[Mapping[str, Any]]:
        payload = await self._request_json("GET", path, use_cache=use_cache)
        if not isinstance(payload, list):
            raise ParseError(f"Expected JSON list from {path}, got {type(payload).__name__}")
        items: list[Mapping[str, Any]] = []
        for item in payload:
            if not isinstance(item, Mapping):
                raise ParseError(f"Expected JSON object element in {path}")
            items.append(item)
        return items

    async def get_products(self, *, use_cache: bool = True) -> list[GrocyProduct]:
        """Read all products from GET /api/objects/products."""
        rows = await self._get_list("/api/objects/products", use_cache=use_cache)
        return [GrocyProduct.from_api(row) for row in rows]

    async def get_product_groups(self, *, use_cache: bool = True) -> list[GrocyProductGroup]:
        """Read all product groups from GET /api/objects/product_groups."""
        rows = await self._get_list("/api/objects/product_groups", use_cache=use_cache)
        return [GrocyProductGroup.from_api(row) for row in rows]

    async def get_product_barcodes(self, *, use_cache: bool = True) -> list[GrocyProductBarcode]:
        """Read all product barcodes from GET /api/objects/product_barcodes."""
        rows = await self._get_list("/api/objects/product_barcodes", use_cache=use_cache)
        return [GrocyProductBarcode.from_api(row) for row in rows]

    async def get_quantity_units(self, *, use_cache: bool = True) -> list[GrocyQuantityUnit]:
        """Read all quantity units from GET /api/objects/quantity_units."""
        rows = await self._get_list("/api/objects/quantity_units", use_cache=use_cache)
        return [GrocyQuantityUnit.from_api(row) for row in rows]

    async def get_stock(self, *, use_cache: bool = True) -> list[GrocyStockEntry]:
        """Read current stock entries from GET /api/stock."""
        rows = await self._get_list("/api/stock", use_cache=use_cache)
        return [GrocyStockEntry.from_api(row) for row in rows]

    async def get_shopping_list(self, *, use_cache: bool = True) -> list[GrocyShoppingListItem]:
        """Read shopping list entries from GET /api/objects/shopping_list."""
        rows = await self._get_list("/api/objects/shopping_list", use_cache=use_cache)
        return [GrocyShoppingListItem.from_api(row) for row in rows]

    async def get_product_userfields(
        self,
        product_id: int,
        *,
        use_cache: bool = True,
    ) -> dict[str, Any]:
        """Read userfields dict for a product via GET /api/userfields/products/<id>."""
        if isinstance(product_id, bool) or product_id <= 0:
            raise ValueError(f"product_id must be a positive int, got {product_id!r}")
        payload = await self._request_json(
            "GET",
            f"/api/userfields/products/{product_id}",
            use_cache=use_cache,
        )
        if not isinstance(payload, Mapping):
            raise ParseError(
                f"Expected JSON object from /api/userfields/products/{product_id}, "
                f"got {type(payload).__name__}"
            )
        return dict(payload)

    async def get_userfield_definitions(
        self,
        *,
        use_cache: bool = True,
    ) -> list[GrocyUserfieldDefinition]:
        """Read configured userfield definitions from GET /api/objects/userfields."""
        rows = await self._get_list("/api/objects/userfields", use_cache=use_cache)
        return [GrocyUserfieldDefinition.from_api(row) for row in rows]

    async def ensure_userfields(
        self,
        dialog: UserDialogChannel,
        *,
        timeout_s: int = 300,
    ) -> list[str]:
        """Create missing Grocery Hub product userfields only after owner confirmation (§11)."""
        if not isinstance(dialog, UserDialogChannel):
            raise TypeError("dialog must implement UserDialogChannel")

        existing = await self.get_userfield_definitions(use_cache=False)
        existing_product_fields = {
            uf.name for uf in existing if uf.entity == "products"
        }
        missing = [
            spec for spec in GROCERY_HUB_USERFIELDS if spec[0] not in existing_product_fields
        ]
        if not missing:
            return []

        field_names = [name for name, _, _ in missing]
        question_id = f"grocy_ensure_userfields:{','.join(sorted(field_names))}"
        answer = await dialog.ask_choice(
            question_id=question_id,
            text=(
                "Grocery Hub needs to create these missing Grocy product userfields: "
                f"{', '.join(field_names)}. Proceed?"
            ),
            options=[
                Option(id="confirm", label="Create userfields in Grocy"),
                Option(id="decline", label="Do not modify Grocy"),
            ],
            timeout_s=timeout_s,
            default="decline",
        )
        if answer.timed_out or answer.value != "confirm":
            return []

        created: list[str] = []
        for idx, (name, caption, field_type) in enumerate(missing, start=1):
            uf_payload: dict[str, Any] = {
                "entity": "products",
                "name": name,
                "caption": caption,
                "type": field_type,
                "show_as_column_in_tables": 0,
                "sort_number": idx,
            }
            if name in GROCERY_HUB_USERFIELD_CONFIGS:
                uf_payload["config"] = GROCERY_HUB_USERFIELD_CONFIGS[name]
            await self._request_json(
                "POST",
                "/api/objects/userfields",
                json_body=uf_payload,
            )
            created.append(name)

        self.invalidate_cache("/api/objects/userfields")
        self.invalidate_cache("/api/objects/products")
        return created

    async def create_product_with_confirmation(
        self,
        proposal: ProductCreateProposal,
        dialog: UserDialogChannel,
        *,
        timeout_s: int = 300,
    ) -> GrocyProduct | None:
        """Create a Grocy product (plus userfields/barcode) only with owner confirmation (§7)."""
        if not isinstance(dialog, UserDialogChannel):
            raise TypeError("dialog must implement UserDialogChannel")

        summary_parts = [f"name={proposal.name!r}"]
        if proposal.brand:
            summary_parts.append(f"brand={proposal.brand!r}")
        if proposal.variant:
            summary_parts.append(f"variant={proposal.variant!r}")
        if proposal.size_text:
            summary_parts.append(f"size={proposal.size_text!r}")
        if proposal.barcode:
            summary_parts.append(f"barcode={proposal.barcode!r}")

        question_id = (
            f"grocy_create_product:{proposal.name.strip().lower()}:"
            f"{proposal.barcode or 'no_barcode'}"
        )
        answer = await dialog.ask_choice(
            question_id=question_id,
            text=f"Create missing Grocy product ({', '.join(summary_parts)})?",
            options=[
                Option(id="confirm", label="Create product in Grocy"),
                Option(id="decline", label="Skip"),
            ],
            timeout_s=timeout_s,
            default="decline",
        )
        if answer.timed_out or answer.value != "confirm":
            return None

        created_resp = await self._request_json(
            "POST",
            "/api/objects/products",
            json_body={
                "name": proposal.name,
                "qu_id_purchase": proposal.qu_id_purchase,
                "qu_id_stock": proposal.qu_id_stock,
                "location_id": proposal.location_id,
            },
        )
        if not isinstance(created_resp, Mapping) or "created_object_id" not in created_resp:
            raise ParseError("Grocy product creation response missing created_object_id")
        product_id = _to_int(created_resp["created_object_id"], field_name="created_object_id")

        userfields_payload: dict[str, Any] = {
            "allow_substitutes": int(proposal.allow_substitutes),
            "watch_price": int(proposal.watch_price),
        }
        if proposal.brand is not None:
            userfields_payload["brand"] = proposal.brand
        if proposal.variant is not None:
            userfields_payload["variant"] = proposal.variant
        if proposal.size_text is not None:
            userfields_payload["size_text"] = proposal.size_text
        if proposal.preferred_merchants:
            userfields_payload["preferred_merchants"] = ",".join(proposal.preferred_merchants)

        await self._request_json(
            "PUT",
            f"/api/userfields/products/{product_id}",
            json_body=userfields_payload,
        )

        if proposal.barcode:
            await self._request_json(
                "POST",
                "/api/objects/product_barcodes",
                json_body={
                    "product_id": product_id,
                    "barcode": proposal.barcode,
                },
            )

        self.invalidate_cache()
        return GrocyProduct(
            id=product_id,
            name=proposal.name,
            location_id=proposal.location_id,
            qu_id_purchase=proposal.qu_id_purchase,
            qu_id_stock=proposal.qu_id_stock,
            userfields=MappingProxyType(userfields_payload),
        )
