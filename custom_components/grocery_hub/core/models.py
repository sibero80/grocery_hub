"""Core immutable domain models and JSON serialization for Grocery Hub."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from typing import TYPE_CHECKING, Any, Literal, Self

from .money import Money, ensure_money

if TYPE_CHECKING:
    from collections.abc import Mapping

type MerchantKind = Literal["vtex", "web", "browser", "whatsapp"]
type NormUnit = Literal["100g", "L", "m", "unit"]
type MatchLevel = Literal[
    "exact_sku",
    "ean",
    "same_brand_variant",
    "same_brand_other_size",
    "substitute",
]
type CartPolicy = Literal["leave", "include", "replace"]
type BrandPolicy = Literal["brand_agnostic", "brand_preferred", "brand_locked"]
type ProductLock = Literal["none", "type_locked", "sku_locked"]
type UnfulfilledReason = Literal[
    "not_found",
    "undeliverable",
    "below_min_order",
    "needs_confirmation",
]

_VALID_MERCHANT_KINDS: frozenset[str] = frozenset({"vtex", "web", "browser", "whatsapp"})
_VALID_NORM_UNITS: frozenset[str] = frozenset({"100g", "L", "m", "unit"})
_VALID_MATCH_LEVELS: frozenset[str] = frozenset(
    {
        "exact_sku",
        "ean",
        "same_brand_variant",
        "same_brand_other_size",
        "substitute",
    }
)
_VALID_CART_POLICIES: frozenset[str] = frozenset({"leave", "include", "replace"})
_VALID_BRAND_POLICIES: frozenset[str] = frozenset(
    {"brand_agnostic", "brand_preferred", "brand_locked"}
)
_VALID_PRODUCT_LOCKS: frozenset[str] = frozenset({"none", "type_locked", "sku_locked"})
_VALID_UNFULFILLED_REASONS: frozenset[str] = frozenset(
    {"not_found", "undeliverable", "below_min_order", "needs_confirmation"}
)


def _parse_datetime(value: datetime | str) -> datetime:
    """Parse an ISO-8601 string or return an existing datetime."""
    if isinstance(value, datetime):
        return value
    if isinstance(value, str):
        parsed = datetime.fromisoformat(value)
        if parsed.tzinfo is None:
            return parsed.replace(tzinfo=UTC)
        return parsed
    raise TypeError(f"Expected datetime or ISO string, got {type(value).__name__}")


def _format_datetime(value: datetime) -> str:
    """Serialize a datetime to ISO-8601 string."""
    return value.isoformat()


def _ensure_positive_int(value: object, *, field_name: str) -> int:
    """Validate strict positive int (rejecting bool and float)."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{field_name} must be int, got {type(value).__name__}")
    if value <= 0:
        raise ValueError(f"{field_name} must be > 0, got {value}")
    return value


def _freeze_tuple[T](items: Sequence[T]) -> tuple[T, ...]:
    """Convert a sequence into an immutable tuple."""
    return items if isinstance(items, tuple) else tuple(items)


class CapabilityMode(StrEnum):
    """Execution mechanism backing a merchant primitive (§6.1, §17.4)."""

    API = "api"
    SCRIPT = "script"
    BROWSER = "browser"
    NONE = "none"


@dataclass(frozen=True, slots=True)
class AdapterCapabilities:
    """Declares how a MerchantAdapter implements each primitive P-1..P-5."""

    get_orders: CapabilityMode = CapabilityMode.NONE
    search: CapabilityMode = CapabilityMode.NONE
    check_availability: CapabilityMode = CapabilityMode.NONE
    add_to_cart: CapabilityMode = CapabilityMode.NONE
    estimate_shipping: CapabilityMode = CapabilityMode.NONE

    def __post_init__(self) -> None:
        for field_name in (
            "get_orders",
            "search",
            "check_availability",
            "add_to_cart",
            "estimate_shipping",
        ):
            val = getattr(self, field_name)
            if not isinstance(val, CapabilityMode):
                object.__setattr__(self, field_name, CapabilityMode(val))

    def to_dict(self) -> dict[str, str]:
        """Serialize capabilities to plain string dictionary."""
        return {
            "get_orders": self.get_orders.value,
            "search": self.search.value,
            "check_availability": self.check_availability.value,
            "add_to_cart": self.add_to_cart.value,
            "estimate_shipping": self.estimate_shipping.value,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Self:
        """Deserialize capabilities from dictionary."""
        return cls(
            get_orders=CapabilityMode(data.get("get_orders", CapabilityMode.NONE)),
            search=CapabilityMode(data.get("search", CapabilityMode.NONE)),
            check_availability=CapabilityMode(
                data.get("check_availability", CapabilityMode.NONE)
            ),
            add_to_cart=CapabilityMode(data.get("add_to_cart", CapabilityMode.NONE)),
            estimate_shipping=CapabilityMode(
                data.get("estimate_shipping", CapabilityMode.NONE)
            ),
        )


@dataclass(frozen=True, slots=True)
class Merchant:
    """Merchant configuration descriptor (§5.1)."""

    id: str
    name: str
    kind: MerchantKind
    base_url: str
    enabled: bool = True

    def __post_init__(self) -> None:
        if not self.id:
            raise ValueError("Merchant.id must be non-empty")
        if self.kind not in _VALID_MERCHANT_KINDS:
            raise ValueError(f"Invalid Merchant.kind: {self.kind!r}")

    def to_dict(self) -> dict[str, Any]:
        """Serialize to JSON-compatible dict."""
        return {
            "id": self.id,
            "name": self.name,
            "kind": self.kind,
            "base_url": self.base_url,
            "enabled": self.enabled,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Self:
        """Deserialize from dict."""
        return cls(
            id=str(data["id"]),
            name=str(data["name"]),
            kind=data["kind"],
            base_url=str(data["base_url"]),
            enabled=bool(data.get("enabled", True)),
        )


@dataclass(frozen=True, slots=True)
class Offer:
    """Normalized product offer from a merchant (§5.1)."""

    merchant_id: str
    sku: str
    name: str
    price: Money
    observed_at: datetime
    ean: str | None = None
    brand: str | None = None
    pack_qty: float | None = None
    pack_unit: str | None = None
    list_price: Money | None = None
    promo: bool = False
    unit_price_norm: Money | None = None
    norm_unit: NormUnit | None = None
    url: str | None = None
    seller: str | None = None

    def __post_init__(self) -> None:
        ensure_money(self.price, field_name="Offer.price")
        if self.list_price is not None:
            ensure_money(self.list_price, field_name="Offer.list_price")
        if self.unit_price_norm is not None:
            ensure_money(self.unit_price_norm, field_name="Offer.unit_price_norm")
        if self.norm_unit is not None and self.norm_unit not in _VALID_NORM_UNITS:
            raise ValueError(f"Invalid Offer.norm_unit: {self.norm_unit!r}")

    def to_dict(self) -> dict[str, Any]:
        """Serialize Offer to JSON-compatible dict."""
        return {
            "merchant_id": self.merchant_id,
            "sku": self.sku,
            "ean": self.ean,
            "name": self.name,
            "brand": self.brand,
            "pack_qty": self.pack_qty,
            "pack_unit": self.pack_unit,
            "price": self.price,
            "list_price": self.list_price,
            "promo": self.promo,
            "unit_price_norm": self.unit_price_norm,
            "norm_unit": self.norm_unit,
            "url": self.url,
            "seller": self.seller,
            "observed_at": _format_datetime(self.observed_at),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Self:
        """Deserialize Offer from dict."""
        return cls(
            merchant_id=str(data["merchant_id"]),
            sku=str(data["sku"]),
            ean=data.get("ean"),
            name=str(data["name"]),
            brand=data.get("brand"),
            pack_qty=data.get("pack_qty"),
            pack_unit=data.get("pack_unit"),
            price=data["price"],
            list_price=data.get("list_price"),
            promo=bool(data.get("promo", False)),
            unit_price_norm=data.get("unit_price_norm"),
            norm_unit=data.get("norm_unit"),
            url=data.get("url"),
            seller=data.get("seller"),
            observed_at=_parse_datetime(data["observed_at"]),
        )


@dataclass(frozen=True, slots=True)
class Availability:
    """Deliverability check result for an item to a hashed address (§5.1)."""

    merchant_id: str
    sku: str
    deliverable: bool
    checked_at: datetime
    address_hash: str
    reason: str | None = None
    max_qty: int | None = None

    def to_dict(self) -> dict[str, Any]:
        """Serialize Availability to JSON-compatible dict."""
        return {
            "merchant_id": self.merchant_id,
            "sku": self.sku,
            "deliverable": self.deliverable,
            "reason": self.reason,
            "max_qty": self.max_qty,
            "checked_at": _format_datetime(self.checked_at),
            "address_hash": self.address_hash,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Self:
        """Deserialize Availability from dict."""
        return cls(
            merchant_id=str(data["merchant_id"]),
            sku=str(data["sku"]),
            deliverable=bool(data["deliverable"]),
            reason=data.get("reason"),
            max_qty=data.get("max_qty"),
            checked_at=_parse_datetime(data["checked_at"]),
            address_hash=str(data["address_hash"]),
        )


@dataclass(frozen=True, slots=True)
class ShippingQuote:
    """Shipping cost and threshold estimate for a merchant basket (§5.1)."""

    merchant_id: str
    subtotal: Money
    fee: Money
    observed_at: datetime
    eta_text: str | None = None
    eta_min_hours: int | None = None
    eta_max_hours: int | None = None
    window: str | None = None
    min_order: Money | None = None
    free_over: Money | None = None

    def __post_init__(self) -> None:
        ensure_money(self.subtotal, field_name="ShippingQuote.subtotal")
        ensure_money(self.fee, field_name="ShippingQuote.fee")
        if self.min_order is not None:
            ensure_money(self.min_order, field_name="ShippingQuote.min_order")
        if self.free_over is not None:
            ensure_money(self.free_over, field_name="ShippingQuote.free_over")

    def to_dict(self) -> dict[str, Any]:
        """Serialize ShippingQuote to JSON-compatible dict."""
        return {
            "merchant_id": self.merchant_id,
            "subtotal": self.subtotal,
            "fee": self.fee,
            "eta_text": self.eta_text,
            "eta_min_hours": self.eta_min_hours,
            "eta_max_hours": self.eta_max_hours,
            "window": self.window,
            "min_order": self.min_order,
            "free_over": self.free_over,
            "observed_at": _format_datetime(self.observed_at),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Self:
        """Deserialize ShippingQuote from dict."""
        return cls(
            merchant_id=str(data["merchant_id"]),
            subtotal=data["subtotal"],
            fee=data["fee"],
            eta_text=data.get("eta_text"),
            eta_min_hours=data.get("eta_min_hours"),
            eta_max_hours=data.get("eta_max_hours"),
            window=data.get("window"),
            min_order=data.get("min_order"),
            free_over=data.get("free_over"),
            observed_at=_parse_datetime(data["observed_at"]),
        )


@dataclass(frozen=True, slots=True)
class Demand:
    """Single requested grocery line item (§5.1)."""

    request_item_id: str
    raw_text: str
    qty: float = 1.0
    grocy_product_id: int | None = None
    unit: str | None = None
    allow_substitutes: bool = True
    brand_lock: bool = False
    brand_policy: BrandPolicy | None = None
    product_lock: ProductLock | None = None
    required_attributes: tuple[str, ...] = ()
    preferred_pack_size: str | None = None

    def __post_init__(self) -> None:
        if isinstance(self.qty, bool) or not isinstance(self.qty, int | float):
            raise TypeError(f"Demand.qty must be numeric, got {type(self.qty).__name__}")
        if self.qty <= 0:
            raise ValueError(f"Demand.qty must be > 0, got {self.qty}")
        if self.brand_policy is not None and self.brand_policy not in _VALID_BRAND_POLICIES:
            raise ValueError(f"Invalid Demand.brand_policy: {self.brand_policy!r}")
        if self.product_lock is not None and self.product_lock not in _VALID_PRODUCT_LOCKS:
            raise ValueError(f"Invalid Demand.product_lock: {self.product_lock!r}")
        object.__setattr__(self, "required_attributes", _freeze_tuple(self.required_attributes))

    def to_dict(self) -> dict[str, Any]:
        """Serialize Demand to JSON-compatible dict."""
        out: dict[str, Any] = {
            "request_item_id": self.request_item_id,
            "grocy_product_id": self.grocy_product_id,
            "raw_text": self.raw_text,
            "qty": self.qty,
            "unit": self.unit,
            "allow_substitutes": self.allow_substitutes,
            "brand_lock": self.brand_lock,
        }
        if self.brand_policy is not None:
            out["brand_policy"] = self.brand_policy
        if self.product_lock is not None:
            out["product_lock"] = self.product_lock
        if self.required_attributes:
            out["required_attributes"] = list(self.required_attributes)
        if self.preferred_pack_size is not None:
            out["preferred_pack_size"] = self.preferred_pack_size
        return out

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Self:
        """Deserialize Demand from dict."""
        raw_req = data.get("required_attributes")
        req_tuple = (
            tuple(str(item) for item in raw_req if str(item).strip())
            if isinstance(raw_req, Sequence) and not isinstance(raw_req, str | bytes)
            else ()
        )
        raw_pref_pack = data.get("preferred_pack_size")
        return cls(
            request_item_id=str(data["request_item_id"]),
            grocy_product_id=data.get("grocy_product_id"),
            raw_text=str(data["raw_text"]),
            qty=data.get("qty", 1.0),
            unit=data.get("unit"),
            allow_substitutes=bool(data.get("allow_substitutes", True)),
            brand_lock=bool(data.get("brand_lock", False)),
            brand_policy=data.get("brand_policy"),
            product_lock=data.get("product_lock"),
            required_attributes=req_tuple,
            preferred_pack_size=str(raw_pref_pack) if raw_pref_pack is not None else None,
        )


@dataclass(frozen=True, slots=True)
class Match:
    """Candidate match between a Demand and a merchant Offer (§5.1)."""

    demand_id: str
    offer: Offer
    level: MatchLevel
    score: float
    auto: bool

    def __post_init__(self) -> None:
        if self.level not in _VALID_MATCH_LEVELS:
            raise ValueError(f"Invalid Match.level: {self.level!r}")
        if isinstance(self.score, bool) or not isinstance(self.score, int | float):
            raise TypeError(f"Match.score must be float, got {type(self.score).__name__}")

    def to_dict(self) -> dict[str, Any]:
        """Serialize Match to JSON-compatible dict."""
        return {
            "demand_id": self.demand_id,
            "offer": self.offer.to_dict(),
            "level": self.level,
            "score": float(self.score),
            "auto": self.auto,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Self:
        """Deserialize Match from dict."""
        return cls(
            demand_id=str(data["demand_id"]),
            offer=Offer.from_dict(data["offer"]),
            level=data["level"],
            score=float(data["score"]),
            auto=bool(data["auto"]),
        )


@dataclass(frozen=True, slots=True)
class QtySku:
    """Quantity + SKU pair passed to availability, shipping, and cart operations (§6.1)."""

    sku: str
    qty: int = 1
    seller: str | None = None

    def __post_init__(self) -> None:
        if not self.sku:
            raise ValueError("QtySku.sku must be non-empty")
        _ensure_positive_int(self.qty, field_name="QtySku.qty")

    def to_dict(self) -> dict[str, Any]:
        """Serialize QtySku to JSON-compatible dict."""
        data: dict[str, Any] = {"sku": self.sku, "qty": self.qty}
        if self.seller is not None:
            data["seller"] = self.seller
        return data

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Self:
        """Deserialize QtySku from dict."""
        return cls(
            sku=str(data["sku"]),
            qty=data.get("qty", 1),
            seller=data.get("seller"),
        )


@dataclass(frozen=True, slots=True)
class Address:
    """Delivery address for availability and shipping simulation (§6.1, §16)."""

    postal_code: str
    country: str = "COL"
    state: str | None = None
    city: str | None = None
    neighborhood: str | None = None
    street: str | None = None
    lat: float | None = None
    lon: float | None = None

    def __post_init__(self) -> None:
        if not self.postal_code.strip():
            raise ValueError("Address.postal_code must be non-empty")
        if self.lat is not None:
            if isinstance(self.lat, bool) or not isinstance(self.lat, int | float):
                raise TypeError(f"Address.lat must be float, got {type(self.lat).__name__}")
            lat_f = float(self.lat)
            if not -90.0 <= lat_f <= 90.0:
                raise ValueError(f"Address.lat out of range [-90, 90]: {lat_f}")
            object.__setattr__(self, "lat", lat_f)
        if self.lon is not None:
            if isinstance(self.lon, bool) or not isinstance(self.lon, int | float):
                raise TypeError(f"Address.lon must be float, got {type(self.lon).__name__}")
            lon_f = float(self.lon)
            if not -180.0 <= lon_f <= 180.0:
                raise ValueError(f"Address.lon out of range [-180, 180]: {lon_f}")
            object.__setattr__(self, "lon", lon_f)

    def __repr__(self) -> str:
        # INV-3 / §16: Never leak street-level address or exact coordinates in logs/reprs.
        street_repr = "***REDACTED***" if self.street else None
        lat_repr = "***REDACTED***" if self.lat is not None else None
        lon_repr = "***REDACTED***" if self.lon is not None else None
        return (
            f"Address(postal_code={self.postal_code!r}, country={self.country!r}, "
            f"state={self.state!r}, city={self.city!r}, neighborhood={self.neighborhood!r}, "
            f"street={street_repr!r}, lat={lat_repr!r}, lon={lon_repr!r})"
        )

    def geo_coordinates_vtex(self) -> list[float] | None:
        """Return [lon, lat] order expected by VTEX regions/simulation APIs, if set."""
        if self.lat is None or self.lon is None:
            return None
        return [self.lon, self.lat]

    def address_hash(self) -> str:
        """Return a stable SHA-256 hash for cache keys without storing raw PII (§16)."""
        canonical = json.dumps(
            {
                "country": self.country.strip().upper(),
                "postal_code": self.postal_code.strip(),
                "state": (self.state or "").strip().lower(),
                "city": (self.city or "").strip().lower(),
                "neighborhood": (self.neighborhood or "").strip().lower(),
                "street": (self.street or "").strip().lower(),
                "lat": f"{self.lat:.6f}" if self.lat is not None else "",
                "lon": f"{self.lon:.6f}" if self.lon is not None else "",
            },
            sort_keys=True,
            separators=(",", ":"),
        )
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    def to_public_dict(self) -> dict[str, Any]:
        """Serialize non-street/non-coordinate location fields safe for diagnostics/logs."""
        return {
            "postal_code": self.postal_code,
            "country": self.country,
            "state": self.state,
            "city": self.city,
            "neighborhood": self.neighborhood,
            "address_hash": self.address_hash(),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Self:
        """Deserialize Address from dict."""
        return cls(
            postal_code=str(data["postal_code"]),
            country=str(data.get("country", "COL")),
            state=data.get("state"),
            city=data.get("city"),
            neighborhood=data.get("neighborhood"),
            street=data.get("street"),
            lat=data.get("lat"),
            lon=data.get("lon"),
        )


@dataclass(frozen=True, slots=True)
class OrderLine:
    """Single line item inside a historical merchant Order (§1.1, §5.2)."""

    sku: str
    name: str
    qty: float
    unit_price: Money
    line_total: Money
    ean: str | None = None
    seller: str | None = None

    def __post_init__(self) -> None:
        ensure_money(self.unit_price, field_name="OrderLine.unit_price")
        ensure_money(self.line_total, field_name="OrderLine.line_total")
        if isinstance(self.qty, bool) or not isinstance(self.qty, int | float):
            raise TypeError(f"OrderLine.qty must be numeric, got {type(self.qty).__name__}")

    def to_dict(self) -> dict[str, Any]:
        """Serialize OrderLine to JSON-compatible dict."""
        return {
            "sku": self.sku,
            "name": self.name,
            "qty": self.qty,
            "unit_price": self.unit_price,
            "line_total": self.line_total,
            "ean": self.ean,
            "seller": self.seller,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Self:
        """Deserialize OrderLine from dict."""
        return cls(
            sku=str(data["sku"]),
            name=str(data["name"]),
            qty=data["qty"],
            unit_price=data["unit_price"],
            line_total=data["line_total"],
            ean=data.get("ean"),
            seller=data.get("seller"),
        )


@dataclass(frozen=True, slots=True)
class Order:
    """Historical order returned by get_orders() (§5.2, §6.1)."""

    merchant_id: str
    external_id: str
    placed_at: datetime
    total: Money
    lines: tuple[OrderLine, ...] = ()
    status: str | None = None
    raw_json_scrubbed: str | None = None

    def __post_init__(self) -> None:
        ensure_money(self.total, field_name="Order.total")
        object.__setattr__(self, "lines", _freeze_tuple(self.lines))

    def to_dict(self) -> dict[str, Any]:
        """Serialize Order to JSON-compatible dict."""
        return {
            "merchant_id": self.merchant_id,
            "external_id": self.external_id,
            "placed_at": _format_datetime(self.placed_at),
            "total": self.total,
            "status": self.status,
            "lines": [line.to_dict() for line in self.lines],
            "raw_json_scrubbed": self.raw_json_scrubbed,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Self:
        """Deserialize Order from dict."""
        return cls(
            merchant_id=str(data["merchant_id"]),
            external_id=str(data["external_id"]),
            placed_at=_parse_datetime(data["placed_at"]),
            total=data["total"],
            status=data.get("status"),
            lines=tuple(OrderLine.from_dict(item) for item in data.get("lines", ())),
            raw_json_scrubbed=data.get("raw_json_scrubbed"),
        )


@dataclass(frozen=True, slots=True)
class CartItem:
    """Line item currently present in a merchant cart (§2 INV-2)."""

    sku: str
    name: str
    qty: int
    unit_price: Money
    line_total: Money
    seller: str | None = None
    deliverable: bool | None = None

    def __post_init__(self) -> None:
        _ensure_positive_int(self.qty, field_name="CartItem.qty")
        ensure_money(self.unit_price, field_name="CartItem.unit_price")
        ensure_money(self.line_total, field_name="CartItem.line_total")

    def to_dict(self) -> dict[str, Any]:
        """Serialize CartItem to JSON-compatible dict."""
        return {
            "sku": self.sku,
            "name": self.name,
            "qty": self.qty,
            "unit_price": self.unit_price,
            "line_total": self.line_total,
            "seller": self.seller,
            "deliverable": self.deliverable,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Self:
        """Deserialize CartItem from dict."""
        return cls(
            sku=str(data["sku"]),
            name=str(data["name"]),
            qty=data["qty"],
            unit_price=data["unit_price"],
            line_total=data["line_total"],
            seller=data.get("seller"),
            deliverable=data.get("deliverable"),
        )


@dataclass(frozen=True, slots=True)
class CartSnapshot:
    """Point-in-time snapshot of a merchant cart for INV-2 safety and restore."""

    merchant_id: str
    captured_at: datetime
    items: tuple[CartItem, ...] = ()
    subtotal: Money = 0
    snapshot_id: str = ""

    def __post_init__(self) -> None:
        ensure_money(self.subtotal, field_name="CartSnapshot.subtotal")
        object.__setattr__(self, "items", _freeze_tuple(self.items))

    @property
    def is_empty(self) -> bool:
        """Return True if the snapshot contains no cart items."""
        return len(self.items) == 0

    def to_qty_skus(self) -> list[QtySku]:
        """Convert snapshot items into QtySku records for restore operations."""
        return [QtySku(sku=item.sku, qty=item.qty, seller=item.seller) for item in self.items]

    def to_dict(self) -> dict[str, Any]:
        """Serialize CartSnapshot to JSON-compatible dict."""
        return {
            "merchant_id": self.merchant_id,
            "captured_at": _format_datetime(self.captured_at),
            "items": [item.to_dict() for item in self.items],
            "subtotal": self.subtotal,
            "snapshot_id": self.snapshot_id,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Self:
        """Deserialize CartSnapshot from dict."""
        return cls(
            merchant_id=str(data["merchant_id"]),
            captured_at=_parse_datetime(data["captured_at"]),
            items=tuple(CartItem.from_dict(item) for item in data.get("items", ())),
            subtotal=data.get("subtotal", 0),
            snapshot_id=str(data.get("snapshot_id", "")),
        )


@dataclass(frozen=True, slots=True)
class CartPolicyChoice:
    """Resolved owner decision for pre-existing cart contents (INV-2)."""

    merchant_id: str
    policy: CartPolicy
    decided_at: datetime
    timed_out: bool = False
    snapshot: CartSnapshot | None = None
    removed_items_confirmed: tuple[CartItem, ...] = ()
    confirmed_by_owner: bool = False

    def __post_init__(self) -> None:
        if self.policy not in _VALID_CART_POLICIES:
            raise ValueError(f"Invalid CartPolicyChoice.policy: {self.policy!r}")
        if self.timed_out and self.policy != "leave":
            raise ValueError("Timed-out cart policy decision MUST default to 'leave' (INV-2)")
        object.__setattr__(
            self,
            "removed_items_confirmed",
            _freeze_tuple(self.removed_items_confirmed),
        )

    def to_dict(self) -> dict[str, Any]:
        """Serialize CartPolicyChoice to JSON-compatible dict."""
        return {
            "merchant_id": self.merchant_id,
            "policy": self.policy,
            "decided_at": _format_datetime(self.decided_at),
            "timed_out": self.timed_out,
            "snapshot": self.snapshot.to_dict() if self.snapshot is not None else None,
            "removed_items_confirmed": [
                item.to_dict() for item in self.removed_items_confirmed
            ],
            "confirmed_by_owner": self.confirmed_by_owner,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Self:
        """Deserialize CartPolicyChoice from dict."""
        snap_raw = data.get("snapshot")
        return cls(
            merchant_id=str(data["merchant_id"]),
            policy=data["policy"],
            decided_at=_parse_datetime(data["decided_at"]),
            timed_out=bool(data.get("timed_out", False)),
            snapshot=CartSnapshot.from_dict(snap_raw) if snap_raw is not None else None,
            removed_items_confirmed=tuple(
                CartItem.from_dict(item) for item in data.get("removed_items_confirmed", ())
            ),
            confirmed_by_owner=bool(data.get("confirmed_by_owner", False)),
        )


@dataclass(frozen=True, slots=True)
class PlanApproval:
    """Explicit owner approval bound to exact basket_hash and max_total (INV-2, INV-7)."""

    quote_id: str
    basket_hash: str
    max_total: Money
    approved_at: datetime
    approved: bool = True
    approver: str = "owner"

    def __post_init__(self) -> None:
        ensure_money(self.max_total, field_name="PlanApproval.max_total")
        if not self.quote_id or not self.basket_hash:
            raise ValueError("PlanApproval requires non-empty quote_id and basket_hash")

    def to_dict(self) -> dict[str, Any]:
        """Serialize PlanApproval to JSON-compatible dict."""
        return {
            "quote_id": self.quote_id,
            "basket_hash": self.basket_hash,
            "max_total": self.max_total,
            "approved_at": _format_datetime(self.approved_at),
            "approved": self.approved,
            "approver": self.approver,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Self:
        """Deserialize PlanApproval from dict."""
        return cls(
            quote_id=str(data["quote_id"]),
            basket_hash=str(data["basket_hash"]),
            max_total=data["max_total"],
            approved_at=_parse_datetime(data["approved_at"]),
            approved=bool(data.get("approved", True)),
            approver=str(data.get("approver", "owner")),
        )


@dataclass(frozen=True, slots=True)
class PlanItem:
    """Single item assigned to a merchant inside a PurchasePlan (§9.3)."""

    demand_id: str
    sku: str
    name: str
    qty: int
    unit_price: Money
    line_total: Money
    match_level: MatchLevel
    substitution: bool
    observed_at: datetime
    grocy_product_id: int | None = None
    unit_price_norm: Money | None = None
    norm_unit: NormUnit | None = None
    seller: str | None = None

    def __post_init__(self) -> None:
        _ensure_positive_int(self.qty, field_name="PlanItem.qty")
        ensure_money(self.unit_price, field_name="PlanItem.unit_price")
        ensure_money(self.line_total, field_name="PlanItem.line_total")
        if self.unit_price_norm is not None:
            ensure_money(self.unit_price_norm, field_name="PlanItem.unit_price_norm")
        if self.norm_unit is not None and self.norm_unit not in _VALID_NORM_UNITS:
            raise ValueError(f"Invalid PlanItem.norm_unit: {self.norm_unit!r}")
        if self.match_level not in _VALID_MATCH_LEVELS:
            raise ValueError(f"Invalid PlanItem.match_level: {self.match_level!r}")

    def to_dict(self) -> dict[str, Any]:
        """Serialize PlanItem matching §9.3 contract."""
        data: dict[str, Any] = {
            "demand_id": self.demand_id,
            "grocy_product_id": self.grocy_product_id,
            "sku": self.sku,
            "name": self.name,
            "qty": self.qty,
            "unit_price": self.unit_price,
            "unit_price_norm": self.unit_price_norm,
            "norm_unit": self.norm_unit,
            "line_total": self.line_total,
            "match_level": self.match_level,
            "substitution": self.substitution,
            "observed_at": _format_datetime(self.observed_at),
        }
        if self.seller is not None:
            data["seller"] = self.seller
        return data

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Self:
        """Deserialize PlanItem from dict."""
        return cls(
            demand_id=str(data["demand_id"]),
            grocy_product_id=data.get("grocy_product_id"),
            sku=str(data["sku"]),
            name=str(data["name"]),
            qty=data["qty"],
            unit_price=data["unit_price"],
            unit_price_norm=data.get("unit_price_norm"),
            norm_unit=data.get("norm_unit"),
            line_total=data["line_total"],
            match_level=data["match_level"],
            substitution=bool(data["substitution"]),
            observed_at=_parse_datetime(data["observed_at"]),
            seller=data.get("seller"),
        )


@dataclass(frozen=True, slots=True)
class MerchantPlan:
    """Per-merchant basket allocation inside a PurchasePlan (§9.3)."""

    merchant: str
    subtotal: Money
    shipping_fee: Money
    items: tuple[PlanItem, ...] = ()
    eta: str | None = None
    free_shipping_gap: Money = 0

    def __post_init__(self) -> None:
        ensure_money(self.subtotal, field_name="MerchantPlan.subtotal")
        ensure_money(self.shipping_fee, field_name="MerchantPlan.shipping_fee")
        ensure_money(self.free_shipping_gap, field_name="MerchantPlan.free_shipping_gap")
        object.__setattr__(self, "items", _freeze_tuple(self.items))

    def to_dict(self) -> dict[str, Any]:
        """Serialize MerchantPlan matching §9.3 contract."""
        return {
            "merchant": self.merchant,
            "subtotal": self.subtotal,
            "shipping_fee": self.shipping_fee,
            "eta": self.eta,
            "free_shipping_gap": self.free_shipping_gap,
            "items": [item.to_dict() for item in self.items],
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Self:
        """Deserialize MerchantPlan from dict."""
        return cls(
            merchant=str(data["merchant"]),
            subtotal=data["subtotal"],
            shipping_fee=data["shipping_fee"],
            eta=data.get("eta"),
            free_shipping_gap=data.get("free_shipping_gap", 0),
            items=tuple(PlanItem.from_dict(item) for item in data.get("items", ())),
        )


@dataclass(frozen=True, slots=True)
class UnfulfilledItem:
    """Demand that could not be fulfilled in a PurchasePlan (§9.3)."""

    demand_id: str
    reason: UnfulfilledReason

    def __post_init__(self) -> None:
        if self.reason not in _VALID_UNFULFILLED_REASONS:
            raise ValueError(f"Invalid UnfulfilledItem.reason: {self.reason!r}")

    def to_dict(self) -> dict[str, Any]:
        """Serialize UnfulfilledItem to JSON-compatible dict."""
        return {"demand_id": self.demand_id, "reason": self.reason}

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Self:
        """Deserialize UnfulfilledItem from dict."""
        return cls(demand_id=str(data["demand_id"]), reason=data["reason"])


@dataclass(frozen=True, slots=True)
class PlanAlternative:
    """Alternative plan summary shown alongside the optimal PurchasePlan (§9.3)."""

    total: Money
    summary: str

    def __post_init__(self) -> None:
        ensure_money(self.total, field_name="PlanAlternative.total")

    def to_dict(self) -> dict[str, Any]:
        """Serialize PlanAlternative to JSON-compatible dict."""
        return {"total": self.total, "summary": self.summary}

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Self:
        """Deserialize PlanAlternative from dict."""
        return cls(total=data["total"], summary=str(data["summary"]))


def compute_basket_hash(
    per_merchant: Sequence[MerchantPlan],
    *,
    currency: str = "COP",
) -> str:
    """Compute canonical SHA-256 basket hash independent of merchant/item ordering."""
    normalized_merchants = []
    for mp in sorted(per_merchant, key=lambda m: m.merchant):
        normalized_items = [
            {
                "demand_id": item.demand_id,
                "sku": item.sku,
                "seller": item.seller or "",
                "qty": item.qty,
                "unit_price": item.unit_price,
                "line_total": item.line_total,
            }
            for item in sorted(
                mp.items,
                key=lambda i: (i.sku, i.seller or "", i.demand_id, i.qty, i.unit_price),
            )
        ]
        normalized_merchants.append(
            {
                "merchant": mp.merchant,
                "subtotal": mp.subtotal,
                "shipping_fee": mp.shipping_fee,
                "items": normalized_items,
            }
        )

    payload = json.dumps(
        {"currency": currency, "per_merchant": normalized_merchants},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


@dataclass(frozen=True, slots=True)
class PurchasePlan:
    """Complete optimized purchase plan returned by UC-1 / planner (§9.3)."""

    quote_id: str
    generated_at: datetime
    total: Money
    basket_hash: str
    max_total: Money
    per_merchant: tuple[MerchantPlan, ...] = ()
    unfulfilled: tuple[UnfulfilledItem, ...] = ()
    alternatives: tuple[PlanAlternative, ...] = ()
    warnings: tuple[str, ...] = ()
    currency: Literal["COP"] = "COP"

    def __post_init__(self) -> None:
        ensure_money(self.total, field_name="PurchasePlan.total")
        ensure_money(self.max_total, field_name="PurchasePlan.max_total")
        if self.currency != "COP":
            raise ValueError(f"Unsupported currency: {self.currency!r}")
        object.__setattr__(self, "per_merchant", _freeze_tuple(self.per_merchant))
        object.__setattr__(self, "unfulfilled", _freeze_tuple(self.unfulfilled))
        object.__setattr__(self, "alternatives", _freeze_tuple(self.alternatives))
        object.__setattr__(self, "warnings", _freeze_tuple(self.warnings))

    def to_dict(self) -> dict[str, Any]:
        """Serialize PurchasePlan matching §9.3 output contract."""
        return {
            "quote_id": self.quote_id,
            "generated_at": _format_datetime(self.generated_at),
            "currency": self.currency,
            "total": self.total,
            "basket_hash": self.basket_hash,
            "max_total": self.max_total,
            "per_merchant": [mp.to_dict() for mp in self.per_merchant],
            "unfulfilled": [u.to_dict() for u in self.unfulfilled],
            "alternatives": [a.to_dict() for a in self.alternatives],
            "warnings": list(self.warnings),
        }

    def to_json(self) -> str:
        """Serialize PurchasePlan to deterministic JSON string."""
        return json.dumps(self.to_dict(), sort_keys=True, ensure_ascii=False)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Self:
        """Deserialize PurchasePlan from dict."""
        return cls(
            quote_id=str(data["quote_id"]),
            generated_at=_parse_datetime(data["generated_at"]),
            currency=data.get("currency", "COP"),
            total=data["total"],
            basket_hash=str(data["basket_hash"]),
            max_total=data["max_total"],
            per_merchant=tuple(
                MerchantPlan.from_dict(mp) for mp in data.get("per_merchant", ())
            ),
            unfulfilled=tuple(
                UnfulfilledItem.from_dict(u) for u in data.get("unfulfilled", ())
            ),
            alternatives=tuple(
                PlanAlternative.from_dict(a) for a in data.get("alternatives", ())
            ),
            warnings=tuple(str(w) for w in data.get("warnings", ())),
        )

    @classmethod
    def from_json(cls, raw_json: str) -> Self:
        """Deserialize PurchasePlan from a JSON string."""
        return cls.from_dict(json.loads(raw_json))


@dataclass(frozen=True, slots=True)
class Option:
    """Selectable choice presented via UserDialogChannel (§12.1)."""

    id: str
    label: str
    description: str | None = None

    def to_dict(self) -> dict[str, Any]:
        """Serialize Option to JSON-compatible dict."""
        return {
            "id": self.id,
            "label": self.label,
            "description": self.description,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Self:
        """Deserialize Option from dict."""
        return cls(
            id=str(data["id"]),
            label=str(data["label"]),
            description=data.get("description"),
        )


@dataclass(frozen=True, slots=True)
class Answer:
    """Owner response returned by UserDialogChannel (§12.1)."""

    question_id: str
    value: str | None
    timed_out: bool = False
    answered_at: datetime | None = None
    channel: str = "mock"

    def to_dict(self) -> dict[str, Any]:
        """Serialize Answer to JSON-compatible dict."""
        return {
            "question_id": self.question_id,
            "value": self.value,
            "timed_out": self.timed_out,
            "answered_at": (
                _format_datetime(self.answered_at)
                if self.answered_at is not None
                else None
            ),
            "channel": self.channel,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Self:
        """Deserialize Answer from dict."""
        answered_at_raw = data.get("answered_at")
        return cls(
            question_id=str(data["question_id"]),
            value=data.get("value"),
            timed_out=bool(data.get("timed_out", False)),
            answered_at=(
                _parse_datetime(answered_at_raw) if answered_at_raw is not None else None
            ),
            channel=str(data.get("channel", "mock")),
        )
