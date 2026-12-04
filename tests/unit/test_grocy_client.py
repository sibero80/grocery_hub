"""Unit and fixture replay tests for core.grocy_client (§11, INV-3)."""

from __future__ import annotations

import json
import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast

import aiohttp
import pytest
from custom_components.grocery_hub.core.dialog import MockDialogChannel
from custom_components.grocery_hub.core.errors import (
    AuthError,
    ParseError,
    RateLimited,
    Unavailable,
)
from custom_components.grocery_hub.core.grocy_client import (
    GROCERY_HUB_USERFIELDS,
    GrocyClient,
    GrocyProduct,
    GrocyProductBarcode,
    GrocyQuantityUnit,
    GrocyShoppingListItem,
    GrocyStockEntry,
    ProductCreateProposal,
)
from custom_components.grocery_hub.core.secrets import RedactedSecret

SAMPLES_DIR = Path(__file__).resolve().parents[2] / "research" / "grocy" / "samples"


@dataclass
class FakeResponse:
    """In-memory GrocyHttpResponse for deterministic tests."""

    status: int
    payload: Any = None
    headers: dict[str, str] = field(default_factory=dict)
    raw_text: str | None = None

    async def text(self) -> str:
        if self.raw_text is not None:
            return self.raw_text
        return json.dumps(self.payload)

    async def json(self) -> Any:
        if self.raw_text is not None:
            return json.loads(self.raw_text)
        return self.payload


type RequestHandler = Callable[[str, str, Mapping[str, str], Any], FakeResponse]


class FakeGrocyTransport:
    """Mock GrocyTransport recording requests and serving scripted responses."""

    def __init__(self, handler: RequestHandler) -> None:
        self._handler = handler
        self.calls: list[dict[str, Any]] = []

    async def request(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        json_body: Any = None,
    ) -> FakeResponse:
        self.calls.append(
            {
                "method": method,
                "url": url,
                "headers": dict(headers or {}),
                "json_body": json_body,
            }
        )
        return self._handler(method, url, headers or {}, json_body)


def _load_sample(name: str) -> dict[str, Any]:
    return cast("dict[str, Any]", json.loads((SAMPLES_DIR / name).read_text(encoding="utf-8")))


@pytest.mark.unit
async def test_grocy_replay_samples_and_api_key_header() -> None:
    """Replay research/grocy/samples/*.json and verify typed dataclasses + auth header."""
    products_sample = _load_sample("products.json")["sample"]
    qu_sample = _load_sample("quantity_units.json")["sample"]
    stock_sample = _load_sample("stock.json")["sample_objects_stock"]
    shopping_sample = _load_sample("shopping_list.json")["sample"]
    barcodes_sample = _load_sample("product_barcodes.json")["sample_expected_unverified"]
    userfields_sample = _load_sample("userfields_product.json")["observed_inline_on_product"]

    routes: dict[str, Any] = {
        "/api/objects/products": products_sample,
        "/api/objects/quantity_units": qu_sample,
        "/api/stock": stock_sample,
        "/api/objects/shopping_list": shopping_sample,
        "/api/objects/product_barcodes": [
            *barcodes_sample,
            {"id": 1, "product_id": 4, "barcode": "7702001053216", "qu_id": 8, "amount": 1},
        ],
        "/api/userfields/products/4": userfields_sample,
    }

    def handler(method: str, url: str, headers: Mapping[str, str], _body: Any) -> FakeResponse:
        assert method == "GET"
        assert headers["GROCY-API-KEY"] == "super-secret-grocy-key-9988"
        for path, payload in routes.items():
            if url.endswith(path):
                return FakeResponse(status=200, payload=payload)
        return FakeResponse(status=404, payload={"error": "not found"})

    transport = FakeGrocyTransport(handler)
    secret = RedactedSecret("super-secret-grocy-key-9988")
    client = GrocyClient(api_key=secret, transport=transport)

    assert "super-secret-grocy-key-9988" not in repr(client)
    assert "super-secret-grocy-key-9988" not in str(client)

    products = await client.get_products()
    units = await client.get_quantity_units()
    stock = await client.get_stock()
    shopping = await client.get_shopping_list()
    barcodes = await client.get_product_barcodes()
    userfields = await client.get_product_userfields(4)

    assert len(products) == 2
    assert isinstance(products[0], GrocyProduct)
    assert products[0].id == 4
    assert products[0].name == "<PRODUCT_1>"
    assert dict(products[0].userfields) == {}

    assert [u.name for u in units] == ["Caja", "Unidad", "Gramo"]
    assert all(isinstance(u, GrocyQuantityUnit) for u in units)

    assert len(stock) == 1
    assert stock[0] == GrocyStockEntry(product_id=4, amount=0.0, is_open=0.0)

    assert len(shopping) == 1
    assert shopping[0] == GrocyShoppingListItem(
        id=4,
        product_id=4,
        shopping_list_id=1,
        amount=1.0,
        note=None,
        done=False,
        row_created_timestamp="2026-08-27 15:23:15",
    )

    assert barcodes == [
        GrocyProductBarcode(id=1, product_id=4, barcode="7702001053216", qu_id=8, amount=1.0)
    ]
    assert userfields == {}


@pytest.mark.unit
async def test_grocy_read_cache_hits_and_ttl_expiry() -> None:
    """Short read cache serves repeat calls within TTL and refreshes after expiry."""
    now = 100.0
    call_count = 0

    def handler(_m: str, _u: str, _h: Mapping[str, str], _b: Any) -> FakeResponse:
        nonlocal call_count
        call_count += 1
        return FakeResponse(status=200, payload=[{"id": call_count, "name": "Unidad"}])

    client = GrocyClient(
        api_key=RedactedSecret("grocy-secret-1234"),
        transport=FakeGrocyTransport(handler),
        cache_ttl_s=30.0,
        clock=lambda: now,
    )

    first = await client.get_quantity_units()
    now = 110.0
    second = await client.get_quantity_units()
    assert call_count == 1
    assert first == second

    now = 131.0
    third = await client.get_quantity_units()
    assert call_count == 2
    assert third[0].id == 2


@pytest.mark.unit
async def test_grocy_retries_backoff_and_secret_redaction_in_logs(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Retries transient errors/429s and never leaks GROCY-API-KEY in logs or exceptions."""
    secret_val = "grocy-key-do-not-leak-7766"
    sleeps: list[float] = []
    responses: list[Any] = [
        aiohttp.ClientConnectionError(f"failed with {secret_val}"),
        FakeResponse(status=429, headers={"Retry-After": "3"}, payload={}),
        FakeResponse(status=503, payload={}),
    ]

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    def handler(_m: str, _u: str, _h: Mapping[str, str], _b: Any) -> FakeResponse:
        item = responses.pop(0)
        if isinstance(item, Exception):
            raise item
        assert isinstance(item, FakeResponse)
        return item

    # Include a 4th success response
    responses.append(FakeResponse(status=200, payload=[]))

    caplog.set_level(logging.WARNING)
    client = GrocyClient(
        api_key=RedactedSecret(secret_val),
        transport=FakeGrocyTransport(handler),
        max_retries=3,
        retry_base_delay_s=0.5,
        sleep_fn=fake_sleep,
    )

    result = await client.get_products()
    assert result == []
    assert sleeps == [0.5, 3.0, 2.0]
    assert secret_val not in caplog.text

    # 401 raises AuthError immediately without retries
    auth_transport = FakeGrocyTransport(
        lambda _m, _u, _h, _b: FakeResponse(status=401, payload={"error": "unauthorized"})
    )
    auth_client = GrocyClient(
        api_key=RedactedSecret(secret_val),
        transport=auth_transport,
        max_retries=3,
        sleep_fn=fake_sleep,
    )
    with pytest.raises(AuthError):
        await auth_client.get_products()
    assert len(auth_transport.calls) == 1

    # Exhausted 429 raises RateLimited
    rl_transport = FakeGrocyTransport(
        lambda _m, _u, _h, _b: FakeResponse(status=429, headers={"Retry-After": "1"}, payload={})
    )
    rl_client = GrocyClient(
        api_key=RedactedSecret(secret_val),
        transport=rl_transport,
        max_retries=1,
        sleep_fn=fake_sleep,
    )
    with pytest.raises(RateLimited):
        await rl_client.get_stock()

    # Exhausted 503 raises Unavailable
    unavail_transport = FakeGrocyTransport(
        lambda _m, _u, _h, _b: FakeResponse(status=503, payload={})
    )
    unavail_client = GrocyClient(
        api_key=RedactedSecret(secret_val),
        transport=unavail_transport,
        max_retries=1,
        sleep_fn=fake_sleep,
    )
    with pytest.raises(Unavailable):
        await unavail_client.get_stock()

    # Invalid JSON raises ParseError without leaking secret
    bad_json_transport = FakeGrocyTransport(
        lambda _m, _u, _h, _b: FakeResponse(status=200, raw_text=f"not-json-{secret_val}")
    )
    bad_json_client = GrocyClient(
        api_key=RedactedSecret(secret_val),
        transport=bad_json_transport,
    )
    with pytest.raises(ParseError) as exc_info:
        await bad_json_client.get_products()
    assert secret_val not in str(exc_info.value)


@pytest.mark.unit
async def test_grocy_writes_blocked_when_owner_declines_or_times_out() -> None:
    """ensure_userfields and create_product_with_confirmation never write without confirmation."""

    def handler(method: str, url: str, _h: Mapping[str, str], _b: Any) -> FakeResponse:
        if method == "GET" and url.endswith("/api/objects/userfields"):
            return FakeResponse(status=200, payload=[])
        raise AssertionError(f"Unexpected write/request: {method} {url}")

    transport = FakeGrocyTransport(handler)
    client = GrocyClient(api_key=RedactedSecret("grocy-secret-1234"), transport=transport)

    # 1. Timeout (no scripted answer) -> decline default -> zero POSTs
    timeout_dialog = MockDialogChannel()
    assert await client.ensure_userfields(timeout_dialog) == []
    proposal = ProductCreateProposal(name="Leche Deslactosada 1L", brand="Alquería", barcode="7701")
    assert await client.create_product_with_confirmation(proposal, timeout_dialog) is None
    assert all(c["method"] == "GET" for c in transport.calls)

    # 2. Explicit decline -> zero POSTs
    uf_decl_qid = (
        "grocy_ensure_userfields:"
        "allow_substitutes,brand,brand_policy,preferred_merchants,"
        "required_attributes,size_text,variant,watch_price"
    )
    decline_dialog = MockDialogChannel(
        scripted_answers={
            uf_decl_qid: "decline",
            "grocy_create_product:leche deslactosada 1l:7701": "decline",
        }
    )
    assert await client.ensure_userfields(decline_dialog) == []
    assert await client.create_product_with_confirmation(proposal, decline_dialog) is None
    assert all(c["method"] == "GET" for c in transport.calls)


@pytest.mark.unit
async def test_grocy_writes_succeed_when_owner_confirms() -> None:
    """ensure_userfields and create_product_with_confirmation execute writes after confirmation."""
    existing_fields = [{"id": 1, "entity": "products", "name": "brand", "type": "text-single-line"}]

    def handler(method: str, url: str, _h: Mapping[str, str], body: Any) -> FakeResponse:
        if method == "GET" and url.endswith("/api/objects/userfields"):
            return FakeResponse(status=200, payload=existing_fields)
        if method == "POST" and url.endswith("/api/objects/userfields"):
            return FakeResponse(status=200, payload={"created_object_id": 99})
        if method == "POST" and url.endswith("/api/objects/products"):
            return FakeResponse(status=200, payload={"created_object_id": 42})
        if method == "PUT" and url.endswith("/api/userfields/products/42"):
            return FakeResponse(status=204)
        if method == "POST" and url.endswith("/api/objects/product_barcodes"):
            return FakeResponse(status=200, payload={"created_object_id": 7})
        return FakeResponse(status=404, payload={})

    transport = FakeGrocyTransport(handler)
    client = GrocyClient(api_key=RedactedSecret("grocy-secret-1234"), transport=transport)

    missing = sorted(name for name, _, _ in GROCERY_HUB_USERFIELDS if name != "brand")
    uf_qid = f"grocy_ensure_userfields:{','.join(missing)}"
    prod_qid = "grocy_create_product:leche deslactosada 1l:7702001053216"
    dialog = MockDialogChannel(scripted_answers={uf_qid: "confirm", prod_qid: "confirm"})

    created_fields = await client.ensure_userfields(dialog)
    assert created_fields == [name for name, _, _ in GROCERY_HUB_USERFIELDS if name != "brand"]

    proposal = ProductCreateProposal(
        name="Leche Deslactosada 1L",
        brand="Alquería",
        variant="Deslactosada",
        size_text="1L",
        barcode="7702001053216",
        preferred_merchants=("exito", "d1"),
        watch_price=True,
    )
    created_product = await client.create_product_with_confirmation(proposal, dialog)
    assert created_product is not None
    assert created_product.id == 42
    assert created_product.userfields["brand"] == "Alquería"
    assert created_product.userfields["watch_price"] == 1

    methods_and_paths = [(c["method"], c["url"].split("grocy", 1)[-1]) for c in transport.calls]
    assert ("POST", "/api/objects/products") in methods_and_paths
    assert ("PUT", "/api/userfields/products/42") in methods_and_paths
    assert ("POST", "/api/objects/product_barcodes") in methods_and_paths


@pytest.mark.unit
async def test_grocy_get_product_groups() -> None:
    def handler(method: str, url: str, _h: Mapping[str, str], _body: Any) -> FakeResponse:
        if method == "GET" and url.endswith("/api/objects/product_groups"):
            return FakeResponse(
                status=200,
                payload=[
                    {
                        "id": 12,
                        "name": "Aseo Casa",
                        "description": "Productos de limpieza",
                        "userfields": {"brand_policy": "brand_agnostic"},
                    }
                ],
            )
        return FakeResponse(status=404, payload={})

    client = GrocyClient(
        api_key=RedactedSecret("grocy-secret-1234"),
        transport=FakeGrocyTransport(handler),
    )
    groups = await client.get_product_groups()
    assert len(groups) == 1
    assert groups[0].id == 12
    assert groups[0].name == "Aseo Casa"
    assert groups[0].userfields["brand_policy"] == "brand_agnostic"
