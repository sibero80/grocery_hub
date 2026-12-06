#!/usr/bin/env python3
"""Run 44-scenario Spanish local assistant benchmark (HA, Music, To-Do, Notes, Multi-Turn).

Drives native OpenAI ``tools`` function calling with ``parallel_tool_calls=True``,
measuring short-turn latency, TTFT, KV prefix reuse, multi-turn carry-over,
parallel tool recall, and restraint. Zero PII, zero credentials.
"""

from __future__ import annotations

import argparse
import asyncio
import itertools
import json
import statistics
import time
import unicodedata
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import aiohttp

REPO_ROOT = Path(__file__).resolve().parents[1]
_DEFAULT_FIXTURE = REPO_ROOT / "tests" / "fixtures" / "llm_local_assistant_suite_es.json"


@dataclass(frozen=True, slots=True)
class ActualCall:
    """Normalized parsed tool call emitted by an OpenAI chat-completions endpoint."""

    call_id: str
    name: str
    arguments: dict[str, Any]
    json_valid: bool
    raw_arguments: str


@dataclass(frozen=True, slots=True)
class TurnGrade:
    """Grading outcome for one assistant inference turn."""

    passed: bool
    matched_expected: int
    expected_count: int
    actual_count: int
    false_positives: int
    detail: str


def normalize_es(text: object) -> str:
    """Lowercase ASCII-folded whitespace-collapsed string for Spanish matching."""
    raw = str(text) if text is not None else ""
    folded = unicodedata.normalize("NFKD", raw)
    ascii_only = "".join(ch for ch in folded if not unicodedata.combining(ch))
    return " ".join(ascii_only.lower().split())


def _flatten_arg_text(value: object) -> str:
    if isinstance(value, list):
        return normalize_es(" ".join(str(item) for item in value))
    return normalize_es(value)


def _clamp01(val: float) -> float:
    return max(0.0, min(1.0, val))


def match_expected_call(expected: dict[str, Any], actual: ActualCall) -> tuple[bool, str]:
    """Check whether one actual tool call satisfies one expected specification."""
    if not actual.json_valid:
        return False, f"{actual.name}:invalid_json"
    if actual.name != str(expected["name"]):
        return False, f"name={actual.name}!={expected['name']}"

    args = actual.arguments

    for key, exp_val in dict(expected.get("args_exact") or {}).items():
        if key not in args:
            return False, f"missing:{key}"
        got_val = args[key]
        if isinstance(exp_val, bool):
            if bool(got_val) is not exp_val:
                return False, f"{key}={got_val!r}!={exp_val!r}"
        elif isinstance(exp_val, int):
            try:
                if int(got_val) != exp_val:
                    return False, f"{key}={got_val!r}!={exp_val}"
            except (TypeError, ValueError):
                return False, f"{key}={got_val!r}!={exp_val}"
        elif normalize_es(got_val) != normalize_es(exp_val):
            return False, f"{key}={got_val!r}!={exp_val!r}"

    for key, allowed in dict(expected.get("args_any_of") or {}).items():
        if key not in args:
            return False, f"missing:{key}"
        got_norm = normalize_es(args[key])
        if got_norm not in {normalize_es(opt) for opt in allowed}:
            return False, f"{key}={args[key]!r} not in {allowed}"

    for key, groups in dict(expected.get("args_contains") or {}).items():
        if key not in args:
            return False, f"missing:{key}"
        haystack = _flatten_arg_text(args[key])
        for group in groups:
            if not any(normalize_es(kw) in haystack for kw in group):
                return False, f"{key}={args[key]!r} missing group {group}"

    any_field_spec = expected.get("args_any_field_contains")
    if isinstance(any_field_spec, dict):
        fields = [str(f) for f in any_field_spec.get("fields", [])]
        groups = list(any_field_spec.get("groups", []))
        combined = " ".join(_flatten_arg_text(args.get(f, "")) for f in fields if f in args)
        for group in groups:
            if not any(normalize_es(kw) in combined for kw in group):
                return False, f"fields={fields} missing group {group} in {combined!r}"

    for key, bounds in dict(expected.get("args_int_range") or {}).items():
        if key not in args:
            return False, f"missing:{key}"
        try:
            num = int(args[key])
        except (TypeError, ValueError):
            return False, f"{key}={args[key]!r} not int"
        lo, hi = int(bounds[0]), int(bounds[1])
        if not (lo <= num <= hi):
            return False, f"{key}={num} not in [{lo},{hi}]"

    return True, "ok"


def grade_turn(
    expected_calls: list[dict[str, Any]],
    actual_calls: list[ActualCall],
    assistant_content: str,
) -> TurnGrade:
    """Grade an assistant turn order-independently against expected tool calls."""
    exp_n = len(expected_calls)
    act_n = len(actual_calls)

    if exp_n == 0:
        if act_n == 0 and len(assistant_content.strip()) >= 4:
            return TurnGrade(
                passed=True,
                matched_expected=0,
                expected_count=0,
                actual_count=0,
                false_positives=0,
                detail="ok_no_tools",
            )
        if act_n > 0:
            names = [c.name for c in actual_calls]
            return TurnGrade(
                passed=False,
                matched_expected=0,
                expected_count=0,
                actual_count=act_n,
                false_positives=act_n,
                detail=f"false_positive_tools={names}",
            )
        return TurnGrade(
            passed=False,
            matched_expected=0,
            expected_count=0,
            actual_count=0,
            false_positives=0,
            detail="empty_assistant_reply",
        )

    if act_n == 0:
        return TurnGrade(
            passed=False,
            matched_expected=0,
            expected_count=exp_n,
            actual_count=0,
            false_positives=0,
            detail="missed_all_tools",
        )

    # Exact bipartite max-cardinality match for small call sets (n <= 4 per turn)
    best_matched = 0
    best_reasons: list[str] = []
    if act_n <= 6 and exp_n <= 6:
        for perm in itertools.permutations(range(act_n), min(exp_n, act_n)):
            matched = 0
            reasons: list[str] = []
            for exp_idx, act_idx in enumerate(perm):
                ok, reason = match_expected_call(expected_calls[exp_idx], actual_calls[act_idx])
                if ok:
                    matched += 1
                else:
                    reasons.append(f"#{exp_idx}({expected_calls[exp_idx]['name']}):{reason}")
            if matched > best_matched or (matched == best_matched and not best_reasons):
                best_matched = matched
                best_reasons = reasons
            if best_matched == exp_n:
                break
    else:
        used: set[int] = set()
        for exp_idx, exp in enumerate(expected_calls):
            found = False
            for act_idx, act in enumerate(actual_calls):
                if act_idx in used:
                    continue
                ok, _ = match_expected_call(exp, act)
                if ok:
                    used.add(act_idx)
                    best_matched += 1
                    found = True
                    break
            if not found:
                best_reasons.append(f"#{exp_idx}({exp['name']}):unmatched")

    false_pos = max(0, act_n - best_matched)
    passed = best_matched == exp_n and act_n == exp_n
    if passed:
        detail = f"ok_tools={[c.name for c in actual_calls]}"
    else:
        detail = (
            f"matched={best_matched}/{exp_n} actual={act_n} "
            f"got={[c.name for c in actual_calls]} issues={best_reasons}"
        )
    return TurnGrade(
        passed=passed,
        matched_expected=best_matched,
        expected_count=exp_n,
        actual_count=act_n,
        false_positives=false_pos,
        detail=detail,
    )


def compute_composite_score(
    *,
    scenario_pass_rate: float,
    tool_f1: float,
    multiturn_acc: float,
    restraint_acc: float,
    warm_median_s: float,
    warm_p95_s: float,
    multiturn_followup_median_s: float,
) -> float:
    """Compute weighted 0-100 Accuracy (65%) + Short-Turn Speed (35%) composite score."""
    acc_pts = (
        30.0 * _clamp01(scenario_pass_rate)
        + 15.0 * _clamp01(tool_f1)
        + 10.0 * _clamp01(multiturn_acc)
        + 10.0 * _clamp01(restraint_acc)
    )
    med_s = warm_median_s if warm_median_s > 0 else 60.0
    p95_s = warm_p95_s if warm_p95_s > 0 else 60.0
    mt_s = multiturn_followup_median_s if multiturn_followup_median_s > 0 else med_s
    speed_pts = (
        20.0 * _clamp01((18.0 - med_s) / 16.0)
        + 10.0 * _clamp01((30.0 - p95_s) / 26.0)
        + 5.0 * _clamp01((15.0 - mt_s) / 13.5)
    )
    return round(acc_pts + speed_pts, 2)


def parse_tool_calls(message: dict[str, Any]) -> list[ActualCall]:
    """Parse OpenAI chat completion message.tool_calls cleanly."""
    raw_calls = message.get("tool_calls") or []
    out: list[ActualCall] = []
    for idx, item in enumerate(raw_calls):
        if not isinstance(item, dict):
            continue
        fn = item.get("function") or {}
        name = str(fn.get("name") or "")
        raw_args = fn.get("arguments")
        parsed: dict[str, Any] = {}
        valid = False
        if isinstance(raw_args, dict):
            parsed = dict(raw_args)
            valid = True
        elif isinstance(raw_args, str):
            try:
                loaded = json.loads(raw_args)
                if isinstance(loaded, dict):
                    parsed = loaded
                    valid = True
            except json.JSONDecodeError:
                valid = False
        out.append(
            ActualCall(
                call_id=str(item.get("id") or f"call_{idx}"),
                name=name,
                arguments=parsed,
                json_valid=valid,
                raw_arguments=str(raw_args),
            )
        )
    return out


async def _call_chat_completion(
    session: aiohttp.ClientSession,
    endpoint: str,
    model: str,
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]],
    *,
    timeout_s: float,
    max_tokens: int,
) -> dict[str, Any]:
    url = f"{endpoint.rstrip('/')}/v1/chat/completions"
    payload = {
        "model": model,
        "messages": messages,
        "tools": tools,
        "tool_choice": "auto",
        "parallel_tool_calls": True,
        "temperature": 0.0,
        "top_p": 1.0,
        "seed": 42,
        "max_tokens": max_tokens,
        "cache_prompt": True,
        "chat_template_kwargs": {"enable_thinking": False},
    }
    t0 = time.perf_counter()
    try:
        client_timeout = aiohttp.ClientTimeout(total=timeout_s)
        async with session.post(url, json=payload, timeout=client_timeout) as resp:
            raw = await resp.text()
            dt = time.perf_counter() - t0
            if resp.status != 200:
                return {"ok": False, "latency_s": dt, "error": f"http_{resp.status}: {raw[:240]}"}
            data = json.loads(raw)
            return {"ok": True, "latency_s": dt, "data": data}
    except (aiohttp.ClientError, TimeoutError, json.JSONDecodeError) as exc:
        return {"ok": False, "latency_s": time.perf_counter() - t0, "error": repr(exc)}


def _extract_tokens_and_timings(data: dict[str, Any]) -> dict[str, float | int]:
    usage = data.get("usage") or {}
    details = usage.get("prompt_tokens_details") or {}
    timings = data.get("timings") or {}

    prompt_n = int(timings.get("prompt_n") or 0)
    cache_n = int(timings.get("cache_n") or 0)
    total_prompt = int(usage.get("prompt_tokens") or (prompt_n + cache_n))
    cached_tokens = int(details.get("cached_tokens") or cache_n)
    if total_prompt <= 0 and (prompt_n + cache_n) > 0:
        total_prompt = prompt_n + cache_n

    return {
        "total_prompt_tokens": total_prompt,
        "cached_tokens": cached_tokens,
        "uncached_prompt_tokens": prompt_n,
        "completion_tokens": int(
            usage.get("completion_tokens") or timings.get("predicted_n") or 0
        ),
        "prompt_ms": round(float(timings.get("prompt_ms") or 0.0), 1),
        "predicted_ms": round(float(timings.get("predicted_ms") or 0.0), 1),
        "decode_tps": round(float(timings.get("predicted_per_second") or 0.0), 2),
        "cache_ratio": round(cached_tokens / total_prompt, 4) if total_prompt > 0 else 0.0,
    }


def _percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = max(0, min(len(ordered) - 1, int(len(ordered) * pct)))
    return ordered[idx]


async def run_assistant_suite(
    endpoint: str,
    model: str,
    label: str,
    fixture: dict[str, Any],
    timeout_s: float,
    *,
    max_tokens: int = 320,
    limit: int | None = None,
    ids: set[str] | None = None,
) -> dict[str, Any]:
    """Run expanded multi-domain local assistant suite sequentially against live server."""
    system_prompt = str(fixture["system_prompt"])
    tools = list(fixture["tools"])
    scenarios = list(fixture["scenarios"])
    if ids:
        scenarios = [s for s in scenarios if str(s["id"]) in ids]
    if limit is not None and limit > 0:
        scenarios = scenarios[:limit]

    scenario_records: list[dict[str, Any]] = []
    all_turn_records: list[dict[str, Any]] = []

    async with aiohttp.ClientSession() as session:
        for sc in scenarios:
            sc_id = str(sc["id"])
            track = str(sc["track"])
            messages: list[dict[str, Any]] = [{"role": "system", "content": system_prompt}]
            turn_logs: list[dict[str, Any]] = []
            sc_passed = True

            for t_idx, turn in enumerate(sc["turns"], start=1):
                if turn.get("user") is not None:
                    messages.append({"role": "user", "content": str(turn["user"])})

                resp = await _call_chat_completion(
                    session,
                    endpoint,
                    model,
                    messages,
                    tools,
                    timeout_s=timeout_s,
                    max_tokens=max_tokens,
                )
                latency_s = round(float(resp["latency_s"]), 3)
                expected_calls = list(turn.get("expected_calls") or [])

                if not resp["ok"]:
                    sc_passed = False
                    turn_rec = {
                        "scenario_id": sc_id,
                        "track": track,
                        "turn": t_idx,
                        "is_followup": t_idx > 1,
                        "is_parallel": len(expected_calls) > 1,
                        "is_restraint": len(expected_calls) == 0,
                        "passed": False,
                        "matched_expected": 0,
                        "expected_count": len(expected_calls),
                        "actual_count": 0,
                        "false_positives": 0,
                        "json_valid": False,
                        "leaked_think": False,
                        "latency_s": latency_s,
                        "detail": str(resp.get("error", "request_error")),
                        "total_prompt_tokens": 0,
                        "cached_tokens": 0,
                        "completion_tokens": 0,
                        "prompt_ms": 0.0,
                        "decode_tps": 0.0,
                        "cache_ratio": 0.0,
                    }
                    turn_logs.append(turn_rec)
                    all_turn_records.append(turn_rec)
                    break

                data = resp["data"]
                msg = (data.get("choices") or [{}])[0].get("message") or {}
                content = str(msg.get("content") or "")
                leaked_think = "<think>" in content or "<|thought|>" in content
                actual_calls = parse_tool_calls(msg)
                json_valid = all(c.json_valid for c in actual_calls)
                grade = grade_turn(expected_calls, actual_calls, content)
                if not grade.passed:
                    sc_passed = False

                metrics = _extract_tokens_and_timings(data)
                turn_rec = {
                    "scenario_id": sc_id,
                    "track": track,
                    "turn": t_idx,
                    "is_followup": t_idx > 1,
                    "is_parallel": len(expected_calls) > 1,
                    "is_restraint": len(expected_calls) == 0,
                    "passed": grade.passed,
                    "matched_expected": grade.matched_expected,
                    "expected_count": grade.expected_count,
                    "actual_count": grade.actual_count,
                    "false_positives": grade.false_positives,
                    "json_valid": json_valid,
                    "leaked_think": leaked_think,
                    "latency_s": latency_s,
                    "detail": grade.detail,
                    "expected": [
                        {"name": e["name"], **{k: v for k, v in e.items() if k != "name"}}
                        for e in expected_calls
                    ],
                    "actual": [
                        {"name": a.name, "args": a.arguments, "valid": a.json_valid}
                        for a in actual_calls
                    ],
                    "content_preview": content.strip()[:160],
                    **metrics,
                }
                turn_logs.append(turn_rec)
                all_turn_records.append(turn_rec)

                # Advance conversation state cleanly for multi-turn tests
                sim_results = turn.get("simulated_tool_results")
                if sim_results:
                    if actual_calls and grade.passed:
                        messages.append(
                            {
                                "role": "assistant",
                                "content": msg.get("content"),
                                "tool_calls": msg.get("tool_calls"),
                            }
                        )
                        for idx, sim_payload in enumerate(sim_results):
                            cid = (
                                actual_calls[idx].call_id
                                if idx < len(actual_calls)
                                else f"call_{idx}"
                            )
                            cname = actual_calls[idx].name if idx < len(actual_calls) else "tool"
                            messages.append(
                                {
                                    "role": "tool",
                                    "tool_call_id": cid,
                                    "name": cname,
                                    "content": str(sim_payload),
                                }
                            )
                    else:
                        canonical = turn.get("canonical_call")
                        if not isinstance(canonical, dict):
                            break
                        cid = f"canon_{sc_id}_{t_idx}"
                        messages.append(
                            {
                                "role": "assistant",
                                "content": None,
                                "tool_calls": [
                                    {
                                        "id": cid,
                                        "type": "function",
                                        "function": {
                                            "name": str(canonical["name"]),
                                            "arguments": json.dumps(canonical["arguments"]),
                                        },
                                    }
                                ],
                            }
                        )
                        messages.append(
                            {
                                "role": "tool",
                                "tool_call_id": cid,
                                "name": str(canonical["name"]),
                                "content": str(sim_results[0]),
                            }
                        )
                else:
                    assistant_text = content.strip() or "¿En qué habitación deseas aplicarlo?"
                    messages.append({"role": "assistant", "content": assistant_text})

            scenario_records.append(
                {
                    "id": sc_id,
                    "track": track,
                    "passed": sc_passed,
                    "turns": turn_logs,
                }
            )

    sc_total = len(scenario_records)
    sc_passed_n = sum(1 for r in scenario_records if r["passed"])
    turn_total = len(all_turn_records)
    turn_passed_n = sum(1 for t in all_turn_records if t["passed"])

    exp_tools = sum(int(t["expected_count"]) for t in all_turn_records)
    act_tools = sum(int(t["actual_count"]) for t in all_turn_records)
    matched_tools = sum(int(t["matched_expected"]) for t in all_turn_records)
    prec = matched_tools / act_tools if act_tools > 0 else (1.0 if exp_tools == 0 else 0.0)
    rec = matched_tools / exp_tools if exp_tools > 0 else 1.0
    f1 = (2 * prec * rec / (prec + rec)) if (prec + rec) > 0 else 0.0

    parallel_turns = [t for t in all_turn_records if t["is_parallel"]]
    parallel_turn_acc = (
        sum(1 for t in parallel_turns if t["passed"]) / len(parallel_turns)
        if parallel_turns
        else 1.0
    )
    par_exp = sum(int(t["expected_count"]) for t in parallel_turns)
    par_matched = sum(int(t["matched_expected"]) for t in parallel_turns)
    parallel_tool_recall = par_matched / par_exp if par_exp > 0 else 1.0

    restraint_turns = [t for t in all_turn_records if t["is_restraint"]]
    restraint_acc = (
        sum(1 for t in restraint_turns if t["passed"]) / len(restraint_turns)
        if restraint_turns
        else 1.0
    )

    mt_scenarios = [s for s in scenario_records if s["track"] == "multiturn"]
    mt_acc = (
        sum(1 for s in mt_scenarios if s["passed"]) / len(mt_scenarios)
        if mt_scenarios
        else 1.0
    )

    valid_json_turns = [t for t in all_turn_records if int(t["actual_count"]) > 0]
    json_valid_rate = (
        sum(1 for t in valid_json_turns if t["json_valid"]) / len(valid_json_turns)
        if valid_json_turns
        else 1.0
    )

    latencies = [float(t["latency_s"]) for t in all_turn_records if float(t["latency_s"]) > 0]
    warm_latencies = latencies[1:] if len(latencies) > 1 else latencies
    warm_turns = all_turn_records[1:] if len(all_turn_records) > 1 else all_turn_records
    warm_ttfts = [float(t["prompt_ms"]) for t in warm_turns if float(t["prompt_ms"]) > 0]
    warm_tps = [float(t["decode_tps"]) for t in warm_turns if float(t["decode_tps"]) > 0]
    warm_cache = [
        float(t["cache_ratio"]) for t in warm_turns if int(t["total_prompt_tokens"]) > 0
    ]
    mt_followups = [
        t for t in all_turn_records if t["is_followup"] and float(t["latency_s"]) > 0
    ]
    mt_latencies = [float(t["latency_s"]) for t in mt_followups]
    mt_cache = [
        float(t["cache_ratio"]) for t in mt_followups if int(t["total_prompt_tokens"]) > 0
    ]

    track_scores: dict[str, str] = {}
    for tk in ("ha", "music", "todo", "notes", "multiturn", "cross_domain", "restraint"):
        sub = [s for s in scenario_records if s["track"] == tk]
        track_scores[tk] = f"{sum(1 for s in sub if s['passed'])}/{len(sub)}"

    warm_median_s = round(statistics.median(warm_latencies), 3) if warm_latencies else 0.0
    warm_p95_s = round(_percentile(warm_latencies, 0.95), 3)
    mt_median_s = round(statistics.median(mt_latencies), 3) if mt_latencies else warm_median_s
    sc_pass_rate = sc_passed_n / sc_total if sc_total > 0 else 0.0

    composite = compute_composite_score(
        scenario_pass_rate=sc_pass_rate,
        tool_f1=f1,
        multiturn_acc=mt_acc,
        restraint_acc=restraint_acc,
        warm_median_s=warm_median_s,
        warm_p95_s=warm_p95_s,
        multiturn_followup_median_s=mt_median_s,
    )

    return {
        "label": label,
        "endpoint": endpoint,
        "model": model,
        "timestamp_utc": datetime.now(tz=UTC).isoformat(),
        "scenarios_passed": sc_passed_n,
        "scenarios_total": sc_total,
        "scenario_accuracy": round(sc_pass_rate, 4),
        "turns_passed": turn_passed_n,
        "turns_total": turn_total,
        "tool_precision": round(prec, 4),
        "tool_recall": round(rec, 4),
        "tool_f1": round(f1, 4),
        "parallel_turn_accuracy": round(parallel_turn_acc, 4),
        "parallel_tool_recall": round(parallel_tool_recall, 4),
        "restraint_accuracy": round(restraint_acc, 4),
        "multiturn_accuracy": round(mt_acc, 4),
        "json_args_valid_rate": round(json_valid_rate, 4),
        "leaked_think_turns": sum(1 for t in all_turn_records if t["leaked_think"]),
        "track_scores": track_scores,
        "cold_latency_s": round(latencies[0], 3) if latencies else 0.0,
        "warm_median_s": warm_median_s,
        "warm_p95_s": warm_p95_s,
        "warm_ttft_median_ms": round(statistics.median(warm_ttfts), 1) if warm_ttfts else 0.0,
        "multiturn_followup_median_s": mt_median_s,
        "decode_tps_median": round(statistics.median(warm_tps), 2) if warm_tps else 0.0,
        "kv_reuse_avg": round(statistics.mean(warm_cache), 4) if warm_cache else 0.0,
        "multiturn_kv_reuse_avg": round(statistics.mean(mt_cache), 4) if mt_cache else 0.0,
        "median_prompt_tokens": int(
            statistics.median(
                [
                    int(t["total_prompt_tokens"])
                    for t in all_turn_records
                    if t["total_prompt_tokens"]
                ]
            )
            if any(t["total_prompt_tokens"] for t in all_turn_records)
            else 0
        ),
        "composite_score": composite,
        "scenarios": scenario_records,
    }


def main() -> int:
    """CLI entrypoint for expanded Spanish local assistant benchmark."""
    parser = argparse.ArgumentParser(
        description="Benchmark local OpenAI LLM on 44-scenario local-control suite."
    )
    parser.add_argument("--endpoint", required=True, help="OpenAI-compatible base URL")
    parser.add_argument("--model", default="default", help="Model field in chat request")
    parser.add_argument("--label", required=True, help="Human-readable run label")
    parser.add_argument("--fixture", type=Path, default=_DEFAULT_FIXTURE)
    parser.add_argument("--timeout", type=float, default=60.0)
    parser.add_argument("--max-tokens", type=int, default=320)
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--ids", default="", help="Comma-separated scenario IDs filter")
    parser.add_argument("--out-json", type=Path, default=None)
    args = parser.parse_args()

    ids = {x.strip() for x in args.ids.split(",") if x.strip()} if args.ids else None
    t0 = time.monotonic()
    fixture = json.loads(args.fixture.read_text(encoding="utf-8"))
    result = asyncio.run(
        run_assistant_suite(
            args.endpoint,
            args.model,
            args.label,
            fixture,
            args.timeout,
            max_tokens=args.max_tokens,
            limit=args.limit,
            ids=ids,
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
        f"[{result['label']}] sc={result['scenarios_passed']}/{result['scenarios_total']} "
        f"({result['scenario_accuracy']:.1%}) F1={result['tool_f1']:.4f} "
        f"par={result['parallel_tool_recall']:.1%} rest={result['restraint_accuracy']:.1%} "
        f"mt={result['multiturn_accuracy']:.1%} warm_med={result['warm_median_s']}s "
        f"p95={result['warm_p95_s']}s ttft={result['warm_ttft_median_ms']}ms "
        f"kv={result['kv_reuse_avg']:.1%} mt_kv={result['multiturn_kv_reuse_avg']:.1%} "
        f"tps={result['decode_tps_median']} score={result['composite_score']} "
        f"wall={result['wall_total_s']}s tracks={result['track_scores']}"
    )
    for sc in result["scenarios"]:
        mark = "PASS" if sc["passed"] else "FAIL"
        turns_summary = " | ".join(
            f"T{t['turn']}:{'OK' if t['passed'] else 'FAIL'}({t['latency_s']}s,{t['detail']})"
            for t in sc["turns"]
        )
        print(f"  {sc['id']} [{sc['track']}] {mark} :: {turns_summary}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
