"""Unit tests for core/llm_assistant.py and LLM-piped flows (INV-6, NFR-3)."""

from __future__ import annotations

import asyncio
import json
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import pytest
from custom_components.grocery_hub.core.adapters.base import MockMerchantAdapter
from custom_components.grocery_hub.core.cache import ResponseCache
from custom_components.grocery_hub.core.dialog import MockDialogChannel
from custom_components.grocery_hub.core.dialog_channels import (
    WHATSAPP_MESSAGE_RECEIVED_EVENT,
    WhatsAppOwnerChannel,
)
from custom_components.grocery_hub.core.invariants import (
    InvariantViolationError,
    verify_no_homeassistant_imports,
)
from custom_components.grocery_hub.core.llm_assistant import (
    SYSTEM_PROMPT_GROCERY_ES,
    LocalLlmConfig,
    MockLocalLlmAssistant,
    OpenAiLocalLlmAssistant,
)
from custom_components.grocery_hub.core.matcher import (
    GrocyProduct,
    InMemorySkuMapStore,
    SkuMapping,
    match_demand,
)
from custom_components.grocery_hub.core.models import (
    Address,
    Demand,
    Offer,
    Option,
)
from custom_components.grocery_hub.core.planner import (
    PlannerConfig,
    QuotePlanner,
    parse_shopping_list_with_llm,
    request_plan_approval,
)
from custom_components.grocery_hub.core.store import GroceryStore

if TYPE_CHECKING:
    from pathlib import Path

pytestmark = pytest.mark.unit

_NOW = datetime(2026, 12, 4, 15, 0, tzinfo=UTC)
_ADDR = Address(
    postal_code="050021",
    country="COL",
    state="Antioquia",
    city="Medellín",
    neighborhood="El Poblado",
    lat=6.2088,
    lon=-75.5651,
)


@dataclass
class _LocalServiceCaller:
    calls: list[tuple[str, str, dict[str, Any]]] = field(default_factory=list)

    async def async_call(
        self,
        domain: str,
        service: str,
        service_data: dict[str, Any],
        *,
        blocking: bool = False,
        return_response: bool = False,
    ) -> dict[str, Any] | None:
        del blocking
        self.calls.append((domain, service, dict(service_data)))
        if return_response:
            return {"message_id": f"msg-{len(self.calls)}"}
        return None


class _LocalEventBus:
    def __init__(self) -> None:
        self.listeners: dict[str, list[Any]] = defaultdict(list)

    def async_listen(self, event_type: str, listener: Any) -> Any:
        self.listeners[event_type].append(listener)
        return lambda: self.listeners[event_type].remove(listener)

    def fire(self, event_type: str, data: dict[str, Any]) -> None:
        ev = type("Ev", (), {"event_type": event_type, "data": data})()
        for fn in list(self.listeners.get(event_type, [])):
            fn(ev)


def test_system_prompt_is_compact_under_2048_tokens_and_url_formatting() -> None:
    # Keep system prompt concise (< 2000 chars) so KV prefix stays far below Qwen3.6's 2048 ckpt
    assert len(SYSTEM_PROMPT_GROCERY_ES) < 2000
    assert (
        LocalLlmConfig(endpoint="http://192.168.1.211:8089").chat_completions_url()
        == "http://192.168.1.211:8089/v1/chat/completions"
    )
    assert (
        LocalLlmConfig(endpoint="http://192.168.1.211:8089/v1").chat_completions_url()
        == "http://192.168.1.211:8089/v1/chat/completions"
    )


@pytest.mark.asyncio
async def test_openai_llm_assistant_inv6_fence_parsing_and_graceful_fallback() -> None:
    cfg = LocalLlmConfig(endpoint="http://192.168.1.211:8089", model="gemma-4-E4B")

    # 1. Valid fenced JSON response + usage metrics captured
    async def _ok_transport(
        url: str,
        headers: Any,
        body: Any,
        timeout_s: float,
    ) -> tuple[int, dict[str, Any]]:
        assert url == "http://192.168.1.211:8089/v1/chat/completions"
        assert headers["Content-Type"] == "application/json"
        assert body["cache_prompt"] is True
        assert body["temperature"] == 0.0
        assert body["chat_template_kwargs"] == {"enable_thinking": False}
        assert body["response_format"]["type"] == "json_schema"
        assert body["response_format"]["json_schema"]["strict"] is True
        assert body["max_tokens"] <= 256
        user_payload = json.loads(body["messages"][1]["content"])
        assert "output_schema" not in user_payload
        assert timeout_s == pytest.approx(20.0)
        return 200, {
            "choices": [
                {
                    "message": {
                        "content": '```json\n{"intent": "shopping_list", "items": '
                        '[{"raw_text": "leche deslactosada", "qty": 2, "unit": "L"}], '
                        '"choice_id": null, "reason": "ok"}\n```'
                    }
                }
            ],
            "usage": {
                "prompt_tokens": 500,
                "completion_tokens": 30,
                "prompt_tokens_details": {"cached_tokens": 450},
            },
        }

    client = OpenAiLocalLlmAssistant(cfg, transport=_ok_transport)
    res = await client.parse_whatsapp_message("Necesito que me pidas dos litros de leche")
    assert res is not None
    assert res.intent == "shopping_list"
    assert len(res.items) == 1
    assert res.items[0].raw_text == "leche deslactosada"
    assert res.items[0].qty == 2.0
    assert client.last_metrics is not None
    assert client.last_metrics.ok is True
    assert client.last_metrics.cached_tokens == 450

    # 2. INV-6 rejects forbidden secret/payment keys cleanly and degrades to None
    async def _secret_leak_transport(*_args: Any) -> tuple[int, dict[str, Any]]:
        return 200, {
            "choices": [
                {
                    "message": {
                        "content": json.dumps(
                            {
                                "intent": "small_talk",
                                "items": [],
                                "api_key": "should-be-blocked",
                            }
                        )
                    }
                }
            ]
        }

    bad_client = OpenAiLocalLlmAssistant(cfg, transport=_secret_leak_transport)
    blocked = await bad_client.parse_whatsapp_message("hola")
    assert blocked is None
    assert bad_client.last_metrics is not None
    assert bad_client.last_metrics.ok is False
    assert "InvariantViolationError" in (bad_client.last_metrics.error or "")

    # 3. Network timeout / HTTP 503 degrades cleanly to None
    async def _timeout_transport(*_args: Any) -> tuple[int, dict[str, Any]]:
        raise TimeoutError("timed out")

    to_client = OpenAiLocalLlmAssistant(cfg, transport=_timeout_transport)
    assert await to_client.parse_whatsapp_message("2 huevos") is None


@pytest.mark.asyncio
async def test_parse_shopping_list_with_llm_handles_conversational_spanish_and_small_talk() -> None:
    catalog = [
        GrocyProduct(
            id=1,
            name="Leche Deslactosada Alquería 1L",
            brand="Alquería",
            size_text="1 L",
            brand_policy="brand_locked",
        ),
        GrocyProduct(
            id=4,
            name="Huevos AAA 15 und",
            size_text="15 und",
            brand_policy="brand_agnostic",
            required_attributes=("AAA",),
        ),
    ]
    llm = MockLocalLlmAssistant(
        message_results={
            "Necesito que pidas leche alquería deslactosada x2 y huevos aaa": {
                "intent": "shopping_list",
                "choice_id": None,
                "items": [
                    {"raw_text": "leche deslactosada alquería", "qty": 2, "unit": None},
                    {"raw_text": "huevos AAA", "qty": 1, "unit": None},
                ],
                "reason": "pedido conversacional",
            },
            "Hola buenos días, hoy dormí súper bien": {
                "intent": "small_talk",
                "choice_id": None,
                "items": [],
                "reason": "saludo",
            },
        }
    )

    demands, unparsed = await parse_shopping_list_with_llm(
        "Necesito que pidas leche alquería deslactosada x2 y huevos aaa",
        grocy_products=catalog,
        llm_assistant=llm,
    )
    assert unparsed == []
    assert [d.grocy_product_id for d in demands] == [1, 4]
    assert demands[0].qty == 2.0

    chat_demands, chat_unparsed = await parse_shopping_list_with_llm(
        "Hola buenos días, hoy dormí súper bien",
        grocy_products=catalog,
        llm_assistant=llm,
    )
    assert chat_demands == []
    assert chat_unparsed == ["Hola buenos días, hoy dormí súper bien"]


@pytest.mark.asyncio
async def test_whatsapp_channel_llm_choice_reply_fallback() -> None:
    services = _LocalServiceCaller()
    bus = _LocalEventBus()
    llm = MockLocalLlmAssistant(
        message_results={
            "La segunda opción porfa": {
                "intent": "choice_reply",
                "choice_id": "opt_b",
                "items": [],
                "reason": "el usuario eligió la opción 2",
            }
        }
    )
    ch = WhatsAppOwnerChannel(
        services,
        bus,
        owner_target="573001112233",
        send_schema="faserf",
        llm_assistant=llm,
    )
    options = [
        Option(id="opt_a", label="Opción A"),
        Option(id="opt_b", label="Opción B"),
    ]
    task = asyncio.create_task(ch.ask_choice("q:llm", "¿Cuál prefieres?", options, 5, None))
    await asyncio.sleep(0)

    bus.fire(
        WHATSAPP_MESSAGE_RECEIVED_EVENT,
        {
            "type": "message",
            "sender_number": "573001112233",
            "text": "La segunda opción porfa",
        },
    )
    ans = await task
    assert ans.value == "opt_b"
    assert ans.timed_out is False
    ch.close()


@pytest.mark.asyncio
async def test_matcher_llm_check_filters_mismatch_and_respects_locks() -> None:
    milk_prod = GrocyProduct(
        id=10,
        name="Leche Deslactosada Alquería 1L",
        brand="Alquería",
        size_text="1 L",
        brand_policy="brand_locked",
    )
    demand = Demand(
        request_item_id="d-milk",
        raw_text="Leche Deslactosada Alquería 1L",
        grocy_product_id=10,
        brand_lock=True,
        brand_policy="brand_locked",
    )
    good_offer = Offer(
        merchant_id="exito",
        sku="EX-GOOD",
        name="Leche Alquería Deslactosada 1L",
        brand="Alquería",
        price=550_000,
        observed_at=_NOW,
    )
    bad_offer = Offer(
        merchant_id="exito",
        sku="EX-BAD",
        name="Bebida Sabor Leche Deslactosada Alquería 1L",
        brand="Alquería",
        price=490_000,
        observed_at=_NOW,
    )
    unsure_offer = Offer(
        merchant_id="d1",
        sku="D1-UNSURE",
        name="Leche Alquería Deslactosada Caja 1L",
        brand="Alquería",
        price=510_000,
        observed_at=_NOW,
    )

    llm = MockLocalLlmAssistant(
        match_results={
            "EX-BAD": {"verdict": "reject", "confidence": 0.96, "reason": "es bebida láctea"},
            "EX-GOOD": {"verdict": "accept", "confidence": 0.99, "reason": "coincide"},
            "D1-UNSURE": {
                "verdict": "ask_owner",
                "confidence": 0.65,
                "reason": "validar empaque",
            },
        }
    )
    dialog = MockDialogChannel(scripted_answers={"sku_map:10:d1": "D1-UNSURE"})
    res = await match_demand(
        demand,
        [bad_offer, good_offer, unsure_offer],
        grocy_product=milk_prod,
        dialog=dialog,
        llm_assistant=llm,
    )
    skus = {m.offer.sku for m in res.matches}
    assert "EX-BAD" not in skus
    assert "EX-GOOD" in skus
    assert "D1-UNSURE" in skus
    # D1-UNSURE was demoted from auto_hits into ask_band so owner confirmed it
    assert any(q["question_id"] == "sku_map:10:d1" for q in dialog.asked_questions)

    # Exact Stage 1 sku_map mapping must bypass LLM completely for zero extra latency
    store = InMemorySkuMapStore()
    store.save_mapping(
        SkuMapping(
            grocy_product_id=10,
            merchant_id="exito",
            sku="EX-GOOD",
            level="exact_sku",
            confirmed_by="owner",
            confirmed_at=_NOW,
        )
    )
    llm_stage1 = MockLocalLlmAssistant()
    res_s1 = await match_demand(
        demand,
        [good_offer],
        grocy_product=milk_prod,
        sku_map_store=store,
        llm_assistant=llm_stage1,
    )
    assert [m.offer.sku for m in res_s1.matches] == ["EX-GOOD"]
    assert llm_stage1.calls == []


@pytest.mark.asyncio
async def test_planner_llm_grocy_linking_and_strict_plan_audit_warnings(tmp_path: Path) -> None:
    store = GroceryStore(tmp_path / "planner_llm.db")
    cache = ResponseCache(store=store, now_wall=lambda: _NOW)
    dialog = MockDialogChannel(
        scripted_answers={
            "cart_policy:exito:q-llm-plan": "leave",
        }
    )
    pet_bag = GrocyProduct(
        id=114,
        name="Bolsa de Basura Pequeña Orgánicos",
        variant="Mascota",
        size_text="50 und",
        category="Aseo Casa",
        brand_policy="brand_agnostic",
        required_attributes=("mascota",),
        search_query="bolsas mascota",
    )
    offer = Offer(
        merchant_id="exito",
        sku="EX-PET-50",
        name="Bolsas Mascota x50 und",
        price=600_000,
        observed_at=_NOW,
    )
    adapter = MockMerchantAdapter(
        id="exito",
        offers=[offer],
        shipping_fee=250_000,
        min_order=0,
    )
    llm = MockLocalLlmAssistant(
        message_results={
            "Mándame unas bolsitas para popo del perro": {
                "intent": "shopping_list",
                "choice_id": None,
                "items": [{"raw_text": "bolsas popo perro", "qty": 1, "unit": None}],
                "reason": "pedido mascota",
            }
        },
        grocy_results={
            "bolsas popo perro": {
                "action": "select",
                "grocy_product_id": 114,
                "reason": "corresponde a bolsas pequeñas mascota/orgánicos",
                "suggested_question": None,
            }
        },
        match_results={
            "EX-PET-50": {"verdict": "accept", "confidence": 0.98, "reason": "ok"}
        },
        plan_audit_results={
            "q-llm-plan": {
                "approved_ok": False,
                "issues": [
                    {
                        "demand_id": "item-001",
                        "merchant_id": "exito",
                        "sku": "EX-PET-50",
                        "severity": "warning",
                        "reason": "Confirmar que el rollo trae dispensador",
                    }
                ],
                "summary": "1 observación",
            }
        },
    )

    planner = QuotePlanner(
        adapters={"exito": adapter},
        store=store,
        cache=cache,
        dialog=dialog,
        config=PlannerConfig(strict_plan_audit=True),
        clock=lambda: _NOW,
        llm_assistant=llm,
    )
    result = await planner.quote_list(
        "Mándame unas bolsitas para popo del perro",
        address=_ADDR,
        grocy_products=[pet_bag],
        quote_id="q-llm-plan",
    )
    assert result.demands[0].grocy_product_id == 114
    assert any("🤖 Auditoría LLM" in w for w in result.plan.warnings)

    # Verification warnings from strict audit must appear when asking owner approval
    await request_plan_approval(
        result.plan,
        dialog,
        availabilities=result.availabilities,
        shipping_quotes=result.live_shipping_quotes,
        now=_NOW,
    )
    approval_q = next(
        q for q in dialog.asked_questions if str(q["question_id"]).startswith("plan_approval:")
    )
    assert "🤖 Auditoría LLM" in approval_q["text"]
    store.close()


def test_inv6_rejects_sensitive_keys_in_mock_stub() -> None:
    stub = MockLocalLlmAssistant(
        message_results={"hola": {"intent": "small_talk", "password": "leak"}}
    )
    with pytest.raises(InvariantViolationError):
        asyncio.run(stub.parse_whatsapp_message("hola"))


@pytest.mark.asyncio
async def test_openai_llm_assistant_json_object_fallback_and_audit_budget() -> None:
    from custom_components.grocery_hub.core.models import (
        MerchantPlan,
        PlanItem,
        PurchasePlan,
        compute_basket_hash,
    )

    seen_bodies: list[dict[str, Any]] = []

    async def _capture_transport(
        _url: str,
        _headers: Any,
        body: Any,
        _timeout_s: float,
    ) -> tuple[int, dict[str, Any]]:
        seen_bodies.append(dict(body))
        return 200, {
            "choices": [
                {
                    "message": {
                        "content": json.dumps(
                            {
                                "approved_ok": True,
                                "issues": [],
                                "summary": "",
                            }
                        )
                    }
                }
            ]
        }

    cfg = LocalLlmConfig(
        endpoint="http://192.168.1.211:8089",
        max_tokens=256,
        use_json_schema=False,
    )
    client = OpenAiLocalLlmAssistant(cfg, transport=_capture_transport)
    gp = GrocyProduct(
        id=4,
        name="Huevos AAA 15 und",
        brand="Kikes",
        size_text="15 und",
        brand_policy="brand_agnostic",
        required_attributes=("aaa",),
    )
    demand = Demand(
        request_item_id="d-eggs",
        raw_text="huevos aaa",
        grocy_product_id=4,
        brand_policy="brand_agnostic",
        required_attributes=("aaa",),
    )
    item = PlanItem(
        demand_id="d-eggs",
        sku="123",
        name="Huevos Santa Reyes AAA x15",
        qty=1,
        unit_price=1_050_000,
        line_total=1_050_000,
        match_level="same_brand_variant",
        substitution=False,
        observed_at=_NOW,
        grocy_product_id=4,
    )
    mp = MerchantPlan(merchant="exito", items=(item,), subtotal=1_050_000, shipping_fee=0)
    plan = PurchasePlan(
        quote_id="q-budget",
        generated_at=_NOW,
        per_merchant=(mp,),
        total=1_050_000,
        max_total=1_250_000,
        basket_hash=compute_basket_hash((mp,)),
    )
    res = await client.audit_purchase_plan(plan, [demand], {4: gp})
    assert res is not None
    assert res.approved_ok is True
    assert len(seen_bodies) == 1
    body = seen_bodies[0]
    assert body["response_format"] == {"type": "json_object"}
    assert body["max_tokens"] >= 512
    user_payload = json.loads(body["messages"][1]["content"])
    assert "output_schema" not in user_payload
    assert user_payload["items"][0]["brand_policy"] == "brand_agnostic"
    assert user_payload["items"][0]["brand"] == "Kikes"


def test_nfr3_llm_assistant_has_zero_homeassistant_imports() -> None:
    assert verify_no_homeassistant_imports() == []
