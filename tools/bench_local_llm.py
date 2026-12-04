#!/usr/bin/env python3
"""Run 24-scenario Colombian Spanish Grocery Hub benchmark against a live local LLM endpoint.

Exercises our real ``OpenAiLocalLlmAssistant`` code path (INV-6 validation,
compact shared system prompt, KV prefix caching flags) across Tasks A-D.
Zero PII, credentials, or real merchant calls.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import statistics
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from custom_components.grocery_hub.core.llm_assistant import (  # noqa: E402
    LocalLlmConfig,
    OpenAiLocalLlmAssistant,
)
from custom_components.grocery_hub.core.matcher import GrocyProduct  # noqa: E402
from custom_components.grocery_hub.core.models import (  # noqa: E402
    Demand,
    MerchantPlan,
    Offer,
    Option,
    PlanItem,
    PurchasePlan,
    compute_basket_hash,
)
from custom_components.grocery_hub.core.units import normalize_text  # noqa: E402

_NOW = datetime(2026, 12, 4, 15, 0, tzinfo=UTC)
_DEFAULT_FIXTURE = REPO_ROOT / "tests" / "fixtures" / "llm_scenarios_es.json"


def _build_grocy_map(raw_catalog: list[dict[str, Any]]) -> dict[int, GrocyProduct]:
    out: dict[int, GrocyProduct] = {}
    for entry in raw_catalog:
        gid = int(entry["id"])
        out[gid] = GrocyProduct(
            id=gid,
            name=str(entry["name"]),
            brand=entry.get("brand"),
            size_text=entry.get("size_text"),
            category=entry.get("category"),
            brand_policy=entry.get("brand_policy"),
            product_lock=entry.get("product_lock"),
            required_attributes=tuple(entry.get("required_attributes") or ()),
        )
    return out


async def run_suite(
    endpoint: str,
    model: str,
    label: str,
    data: dict[str, Any],
    timeout_s: float,
    *,
    use_json_schema: bool = True,
) -> dict[str, Any]:
    """Run all Grocery Hub LLM scenarios sequentially and grade accuracy + speed."""
    grocy_by_id = _build_grocy_map(data["grocy_catalog"])

    assistant = OpenAiLocalLlmAssistant(
        LocalLlmConfig(
            endpoint=endpoint,
            model=model,
            timeout_s=timeout_s,
            max_tokens=384,
            temperature=0.0,
            strict_plan_audit=True,
            use_json_schema=use_json_schema,
        )
    )

    records: list[dict[str, Any]] = []

    # Task A: conversational WhatsApp parsing, small-talk restraint, and choice replies
    for case in data["task_a_messages"]:
        opts = [
            Option(id=str(o["id"]), label=str(o["label"]))
            for o in case.get("pending_options", [])
        ]
        res = await assistant.parse_whatsapp_message(
            str(case["text"]),
            pending_question=case.get("pending_question"),
            pending_options=opts,
        )
        m = assistant.last_metrics
        passed = False
        detail = "none_or_error"
        if res is not None:
            exp_intent = str(case["expected_intent"])
            if exp_intent == "shopping_list":
                kw_groups = case.get("expected_keywords_all", [])
                joined_items = normalize_text(
                    " ".join(f"{it.raw_text} {' '.join(it.attributes)}" for it in res.items)
                )
                kw_ok = all(
                    any(normalize_text(kw) in joined_items for kw in group)
                    for group in kw_groups
                )
                passed = (
                    res.intent == "shopping_list"
                    and len(res.items) >= int(case.get("expected_min_items", 1))
                    and kw_ok
                )
                detail = f"intent={res.intent} n={len(res.items)} kw_ok={kw_ok}"
            elif exp_intent == "choice_reply":
                passed = (
                    res.intent == "choice_reply"
                    and res.choice_id == case.get("expected_choice_id")
                )
                detail = f"intent={res.intent} choice_id={res.choice_id!r}"
            else:
                passed = res.intent == exp_intent and len(res.items) == 0
                detail = f"intent={res.intent} n={len(res.items)}"

        records.append(
            {
                "id": case["id"],
                "task": "A_message",
                "passed": passed,
                "detail": detail,
                "latency_ms": m.latency_ms if m else 0.0,
                "prompt_tokens": m.prompt_tokens if m else 0,
                "cached_tokens": m.cached_tokens if m else 0,
                "completion_tokens": m.completion_tokens if m else 0,
                "ok": m.ok if m else False,
                "error": m.error if m else "no_metrics",
            }
        )

    # Task B: ambiguous / colloquial Grocy linking
    for case in data["task_b_grocy"]:
        cands = [grocy_by_id[int(cid)] for cid in case["candidate_ids"]]
        res_b = await assistant.disambiguate_grocy_product(str(case["demand_text"]), cands)
        m = assistant.last_metrics
        passed = False
        detail = "none_or_error"
        if res_b is not None:
            exp_act = str(case["expected_action"])
            exp_gid = case.get("expected_grocy_id")
            if exp_act == "select":
                passed = res_b.action == "select" and res_b.grocy_product_id == exp_gid
            else:
                passed = res_b.action == exp_act
            detail = f"action={res_b.action} gid={res_b.grocy_product_id}"

        records.append(
            {
                "id": case["id"],
                "task": "B_grocy",
                "passed": passed,
                "detail": detail,
                "latency_ms": m.latency_ms if m else 0.0,
                "prompt_tokens": m.prompt_tokens if m else 0,
                "cached_tokens": m.cached_tokens if m else 0,
                "completion_tokens": m.completion_tokens if m else 0,
                "ok": m.ok if m else False,
                "error": m.error if m else "no_metrics",
            }
        )

    # Task C: semantic offer matching sanity check
    for case in data["task_c_offers"]:
        gp = grocy_by_id[int(case["grocy_id"])]
        demand = Demand(
            request_item_id=f"c-{case['id']}",
            raw_text=str(case["demand_raw"]),
            grocy_product_id=gp.id,
            brand_lock=(gp.brand_policy == "brand_locked"),
            brand_policy=gp.brand_policy,
            product_lock=gp.product_lock,
            required_attributes=gp.required_attributes,
            preferred_pack_size=gp.size_text,
        )
        raw_off = case["offer"]
        offer = Offer(
            merchant_id=str(raw_off["merchant_id"]),
            sku=str(raw_off["sku"]),
            name=str(raw_off["name"]),
            brand=raw_off.get("brand"),
            price=int(raw_off["price"]),
            observed_at=_NOW,
        )
        res_c = await assistant.check_offer_match(
            demand,
            offer,
            grocy_product=gp,
            score_total=float(case.get("score_total", 0.8)),
        )
        m = assistant.last_metrics
        passed = False
        detail = "none_or_error"
        if res_c is not None:
            exp_v = str(case["expected_verdict"])
            passed = res_c.verdict == exp_v
            detail = f"verdict={res_c.verdict} conf={res_c.confidence:.2f}"

        records.append(
            {
                "id": case["id"],
                "task": "C_offer",
                "passed": passed,
                "detail": detail,
                "latency_ms": m.latency_ms if m else 0.0,
                "prompt_tokens": m.prompt_tokens if m else 0,
                "cached_tokens": m.cached_tokens if m else 0,
                "completion_tokens": m.completion_tokens if m else 0,
                "ok": m.ok if m else False,
                "error": m.error if m else "no_metrics",
            }
        )

    # Task D: strict final PurchasePlan audit
    for case in data["task_d_audits"]:
        demands_d: list[Demand] = []
        for d_raw in case["demands"]:
            gid = int(d_raw["grocy_id"])
            gp = grocy_by_id[gid]
            demands_d.append(
                Demand(
                    request_item_id=str(d_raw["id"]),
                    raw_text=str(d_raw["raw_text"]),
                    grocy_product_id=gid,
                    brand_lock=(gp.brand_policy == "brand_locked"),
                    brand_policy=gp.brand_policy,
                    product_lock=gp.product_lock,
                    required_attributes=gp.required_attributes,
                    preferred_pack_size=gp.size_text,
                )
            )
        by_merchant: dict[str, list[PlanItem]] = {}
        for p_raw in case["plan_items"]:
            mid = str(p_raw["merchant"])
            up = int(p_raw["unit_price"])
            qty = int(p_raw["qty"])
            by_merchant.setdefault(mid, []).append(
                PlanItem(
                    demand_id=str(p_raw["demand_id"]),
                    sku=str(p_raw["sku"]),
                    name=str(p_raw["name"]),
                    qty=qty,
                    unit_price=up,
                    line_total=up * qty,
                    match_level="exact_sku",
                    substitution=False,
                    observed_at=_NOW,
                )
            )
        mp_list = [
            MerchantPlan(
                merchant=mid,
                items=tuple(items),
                subtotal=sum(it.line_total for it in items),
                shipping_fee=250_000,
            )
            for mid, items in sorted(by_merchant.items())
        ]
        total_cop = sum(mp.subtotal + mp.shipping_fee for mp in mp_list)
        plan = PurchasePlan(
            quote_id=str(case["quote_id"]),
            generated_at=_NOW,
            per_merchant=tuple(mp_list),
            total=total_cop,
            max_total=total_cop + 200_000,
            basket_hash=compute_basket_hash(mp_list),
        )
        res_d = await assistant.audit_purchase_plan(plan, demands_d, grocy_by_id)
        m = assistant.last_metrics
        passed = False
        detail = "none_or_error"
        if res_d is not None:
            exp_ok = bool(case["expected_approved_ok"])
            exp_skus = {str(s) for s in case.get("expected_flagged_skus", [])}
            got_skus = {iss.sku for iss in res_d.issues if iss.sku}
            if exp_ok:
                passed = res_d.approved_ok is True
            else:
                passed = (res_d.approved_ok is False) and (
                    not exp_skus or exp_skus <= got_skus or bool(res_d.issues)
                )
                if exp_skus and not (exp_skus <= got_skus):
                    # Also check if any expected SKU appears in issue reasons
                    joined_reasons = " ".join(iss.reason for iss in res_d.issues)
                    sku_in_reason = all(s in joined_reasons or s in got_skus for s in exp_skus)
                    passed = (res_d.approved_ok is False) and sku_in_reason
            detail = f"approved_ok={res_d.approved_ok} flagged={sorted(got_skus)}"

        records.append(
            {
                "id": case["id"],
                "task": "D_audit",
                "passed": passed,
                "detail": detail,
                "latency_ms": m.latency_ms if m else 0.0,
                "prompt_tokens": m.prompt_tokens if m else 0,
                "cached_tokens": m.cached_tokens if m else 0,
                "completion_tokens": m.completion_tokens if m else 0,
                "ok": m.ok if m else False,
                "error": m.error if m else "no_metrics",
            }
        )

    warm_latencies = [float(r["latency_ms"]) for r in records[1:] if float(r["latency_ms"]) > 0]
    p95_idx = max(0, min(len(warm_latencies) - 1, int(len(warm_latencies) * 0.95)))
    p95_ms = sorted(warm_latencies)[p95_idx] if warm_latencies else 0.0
    by_task: dict[str, str] = {}
    for task_key in ("A_message", "B_grocy", "C_offer", "D_audit"):
        sub = [r for r in records if r["task"] == task_key]
        by_task[task_key] = f"{sum(1 for r in sub if r['passed'])}/{len(sub)}"

    total_passed = sum(1 for r in records if r["passed"])
    valid_json_n = sum(1 for r in records if r["ok"])
    cache_ratios = [
        r["cached_tokens"] / r["prompt_tokens"]
        for r in records[1:]
        if int(r["prompt_tokens"]) > 0
    ]

    return {
        "label": label,
        "endpoint": endpoint,
        "model": model,
        "timestamp_utc": datetime.now(tz=UTC).isoformat(),
        "total_scenarios": len(records),
        "total_passed": total_passed,
        "accuracy": round(total_passed / max(1, len(records)), 4),
        "json_inv6_valid_rate": round(valid_json_n / max(1, len(records)), 4),
        "task_scores": by_task,
        "cold_latency_ms": round(float(records[0]["latency_ms"]), 1) if records else 0.0,
        "warm_median_ms": round(statistics.median(warm_latencies), 1) if warm_latencies else 0.0,
        "warm_p95_ms": round(p95_ms, 1),
        "median_prompt_tokens": int(
            statistics.median([int(r["prompt_tokens"]) for r in records]) if records else 0
        ),
        "avg_kv_cache_ratio": round(statistics.mean(cache_ratios), 3) if cache_ratios else 0.0,
        "records": records,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Benchmark local LLM on 24 Grocery Hub scenarios.")
    parser.add_argument("--endpoint", required=True, help="OpenAI-compatible base URL")
    parser.add_argument("--model", default="default", help="Model name field")
    parser.add_argument("--label", required=True, help="Human-readable label")
    parser.add_argument("--fixture", type=Path, default=_DEFAULT_FIXTURE)
    parser.add_argument("--timeout", type=float, default=60.0)
    parser.add_argument("--no-json-schema", action="store_true")
    parser.add_argument("--out-json", type=Path, default=None)
    args = parser.parse_args()

    t0 = time.monotonic()
    fixture_data = json.loads(args.fixture.read_text(encoding="utf-8"))
    result = asyncio.run(
        run_suite(
            args.endpoint,
            args.model,
            args.label,
            fixture_data,
            args.timeout,
            use_json_schema=not args.no_json_schema,
        )
    )
    result["wall_total_s"] = round(time.monotonic() - t0, 2)

    if args.out_json is not None:
        args.out_json.parent.mkdir(parents=True, exist_ok=True)
        args.out_json.write_text(
            json.dumps(result, indent=2, ensure_ascii=False),
            encoding="utf-8",
        )

    print(
        f"[{result['label']}] passed={result['total_passed']}/{result['total_scenarios']} "
        f"({result['accuracy']:.1%}) json={result['json_inv6_valid_rate']:.1%} "
        f"tasks={result['task_scores']} cold={result['cold_latency_ms']}ms "
        f"warm_med={result['warm_median_ms']}ms p95={result['warm_p95_ms']}ms "
        f"kv_reuse={result['avg_kv_cache_ratio']:.1%} wall={result['wall_total_s']}s"
    )
    for r in result["records"]:
        mark = "PASS" if r["passed"] else "FAIL"
        print(
            f"  {r['id']} ({r['task']}): {mark} | {r['latency_ms']}ms | "
            f"tok={r['cached_tokens']}/{r['prompt_tokens']}->{r['completion_tokens']} | "
            f"{r['detail']} {('ERR=' + str(r['error'])) if r['error'] else ''}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
