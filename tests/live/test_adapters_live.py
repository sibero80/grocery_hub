"""Opt-in strictly read-only live adapter verification (GROCERY_LIVE=1).

Safety invariants enforced by this module:
- INV-1: NEVER calls any checkout, payment, or order-placement endpoint.
- INV-2: Strictly READ-ONLY (health_canary, search, stateless check_availability,
  and stateless estimate_shipping). NEVER calls add_to_cart or mutates carts.
- INV-3: Uses only public Colombian municipal addresses; never reads login/sites.
- INV-4: All HTTP traffic flows through ManagedHttpSessionFactory + RateLimiter
  with >= 4.5s polite throttling between requests per merchant.
- Exito runs against the VTEX account host (exitocol.vtexcommercestable.com.br),
  which is not Cloudflare-challenged; www.exito.com remains the public storefront.
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from custom_components.grocery_hub.core import (
    Address,
    QtySku,
    is_live_tests_enabled,
)
from custom_components.grocery_hub.core.adapters.d1 import D1Adapter
from custom_components.grocery_hub.core.adapters.euro import EuroAdapter
from custom_components.grocery_hub.core.adapters.exito import ExitoAdapter
from custom_components.grocery_hub.core.adapters.vaquita import VaquitaAdapter
from custom_components.grocery_hub.core.http_client import ManagedHttpSessionFactory
from custom_components.grocery_hub.core.models import (
    Availability,
    Offer,
    ShippingQuote,
)
from custom_components.grocery_hub.core.ratelimit import MerchantRateConfig, RateLimiter

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

_REPO_ROOT = Path(__file__).resolve().parents[2]
_SEARCH_QUERY = "leche deslactosada 1l"

# Public municipal coordinates/neighborhoods only (INV-3: zero personal data).
_D1_MEDELLIN_ADDRESS = Address(
    postal_code="050021",
    country="COL",
    city="Medellín",
    neighborhood="El Poblado",
    lat=6.2107,
    lon=-75.5705,
)
_EURO_MEDELLIN_ADDRESS = Address(
    postal_code="05001",
    country="COL",
    state="Antioquia",
    city="Medellín",
    neighborhood="El Poblado",
    lat=6.199684,
    lon=-75.56513,
)
_VAQUITA_MEDELLIN_ADDRESS = Address(
    postal_code="050021",
    country="COL",
    city="Medellín",
    neighborhood="El Poblado",
)
_EXITO_BOGOTA_ADDRESS = Address(
    postal_code="110111",
    country="COL",
    city="Bogotá",
    state="Cundinamarca",
    lat=4.7110,
    lon=-74.0721,
)

pytestmark = [
    pytest.mark.live,
    pytest.mark.skipif(
        not is_live_tests_enabled(),
        reason="Live read-only adapter tests require GROCERY_LIVE=1",
    ),
]


@pytest.fixture
async def live_session_factory(tmp_path: Path) -> AsyncIterator[ManagedHttpSessionFactory]:
    """Central ManagedHttpSessionFactory + RateLimiter enforcing >= 4.5s intervals."""
    limiter = RateLimiter(
        default_config=MerchantRateConfig(
            min_interval_s=5.0,
            jitter_ratio=0.1,
            daily_cap=100,
        )
    )
    factory = ManagedHttpSessionFactory(
        limiter,
        research_dir=_REPO_ROOT / "research",
        sessions_dir=tmp_path / "sessions",
    )
    try:
        yield factory
    finally:
        await factory.close_all()


def _assert_valid_live_offers(offers: list[Offer], *, expected_merchant: str) -> None:
    assert len(offers) >= 1
    for offer in offers:
        assert offer.merchant_id == expected_merchant
        assert offer.sku.strip()
        assert offer.name.strip()
        assert isinstance(offer.price, int)
        # INV-8 sanity guard: Colombian grocery items in centavos (>= 500 COP).
        assert offer.price >= 50_000


async def test_d1_live_readonly(live_session_factory: ManagedHttpSessionFactory) -> None:
    """Verify D1 health_canary, search, stateless check_availability, and estimate_shipping."""
    adapter = D1Adapter(live_session_factory, default_address=_D1_MEDELLIN_ADDRESS)

    assert await adapter.health_canary() is True

    offers = await adapter.search(_SEARCH_QUERY, limit=5)
    _assert_valid_live_offers(offers, expected_merchant="d1")

    probe = offers[0]
    items = [QtySku(sku=probe.sku, qty=1, seller=probe.seller or "1")]

    avail = await adapter.check_availability(items, _D1_MEDELLIN_ADDRESS)
    assert len(avail) == 1
    assert isinstance(avail[0], Availability)
    assert avail[0].merchant_id == "d1"
    assert avail[0].sku == probe.sku
    assert avail[0].address_hash == _D1_MEDELLIN_ADDRESS.address_hash()
    assert avail[0].deliverable is True

    quote = await adapter.estimate_shipping(items, _D1_MEDELLIN_ADDRESS)
    assert isinstance(quote, ShippingQuote)
    assert quote.merchant_id == "d1"
    assert isinstance(quote.subtotal, int)
    assert quote.subtotal >= 50_000
    assert isinstance(quote.fee, int)
    assert quote.fee >= 0


async def test_euro_live_readonly(live_session_factory: ManagedHttpSessionFactory) -> None:
    """Verify Euro health_canary, search, stateless check_availability, and estimate_shipping."""
    adapter = EuroAdapter(live_session_factory, default_address=_EURO_MEDELLIN_ADDRESS)

    assert await adapter.health_canary() is True

    offers = await adapter.search(_SEARCH_QUERY, limit=5)
    _assert_valid_live_offers(offers, expected_merchant="euro")

    probe = offers[0]
    items = [QtySku(sku=probe.sku, qty=1, seller=probe.seller or "1")]

    avail = await adapter.check_availability(items, _EURO_MEDELLIN_ADDRESS)
    assert len(avail) == 1
    assert isinstance(avail[0], Availability)
    assert avail[0].merchant_id == "euro"
    assert avail[0].sku == probe.sku
    assert avail[0].address_hash == _EURO_MEDELLIN_ADDRESS.address_hash()
    if avail[0].deliverable:
        assert avail[0].max_qty == 5

    quote = await adapter.estimate_shipping(items, _EURO_MEDELLIN_ADDRESS)
    assert isinstance(quote, ShippingQuote)
    assert quote.merchant_id == "euro"
    assert isinstance(quote.subtotal, int)
    assert isinstance(quote.fee, int)
    assert quote.fee >= 0
    assert quote.min_order == 2_000_000
    assert quote.free_over is None


async def test_vaquita_live_readonly(live_session_factory: ManagedHttpSessionFactory) -> None:
    """Verify Vaquita health_canary, search, stateless check_availability, and estimate_shipping."""
    adapter = VaquitaAdapter(live_session_factory)

    assert await adapter.health_canary() is True

    offers = await adapter.search(_SEARCH_QUERY, limit=5)
    _assert_valid_live_offers(offers, expected_merchant="vaquita")

    probe = offers[0]
    items = [QtySku(sku=probe.sku, qty=1)]

    avail = await adapter.check_availability(items, _VAQUITA_MEDELLIN_ADDRESS)
    assert len(avail) == 1
    assert isinstance(avail[0], Availability)
    assert avail[0].merchant_id == "vaquita"
    assert avail[0].sku == probe.sku
    assert avail[0].address_hash == _VAQUITA_MEDELLIN_ADDRESS.address_hash()
    assert avail[0].deliverable is True

    quote = await adapter.estimate_shipping(items, _VAQUITA_MEDELLIN_ADDRESS)
    assert isinstance(quote, ShippingQuote)
    assert quote.merchant_id == "vaquita"
    assert isinstance(quote.subtotal, int)
    assert quote.subtotal >= 50_000
    assert isinstance(quote.fee, int)
    assert quote.fee > 0
    assert quote.min_order == 3_000_000


async def test_exito_live_readonly(live_session_factory: ManagedHttpSessionFactory) -> None:
    """Verify Exito read-only endpoints over the VTEX account host (no Cloudflare)."""
    adapter = ExitoAdapter(live_session_factory, default_address=_EXITO_BOGOTA_ADDRESS)

    assert await adapter.health_canary() is True

    offers = await adapter.search(_SEARCH_QUERY, limit=5)
    _assert_valid_live_offers(offers, expected_merchant="exito")

    probe = offers[0]
    items = [QtySku(sku=probe.sku, qty=1, seller=probe.seller or "1")]

    cart_before = await adapter.read_cart()
    avail = await adapter.check_availability(items, _EXITO_BOGOTA_ADDRESS)
    assert len(avail) == 1
    assert isinstance(avail[0], Availability)
    assert avail[0].merchant_id == "exito"
    assert avail[0].sku == probe.sku
    assert avail[0].deliverable is True

    # AC-3: availability is stateless; the owner's cart is byte-identical afterwards.
    cart_after = await adapter.read_cart()
    assert cart_after.items == cart_before.items
    assert cart_after.subtotal == cart_before.subtotal

    quote = await adapter.estimate_shipping(items, _EXITO_BOGOTA_ADDRESS)
    assert isinstance(quote, ShippingQuote)
    assert quote.merchant_id == "exito"
    assert isinstance(quote.subtotal, int)
    assert quote.subtotal > 0
    assert isinstance(quote.fee, int)
    assert quote.fee > 0
