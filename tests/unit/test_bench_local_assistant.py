"""Unit tests for expanded local assistant benchmark fixture and grading harness."""

from __future__ import annotations

import json
import re
from pathlib import Path

from tools.bench_local_assistant import (
    ActualCall,
    compute_composite_score,
    grade_turn,
    match_expected_call,
    normalize_es,
    parse_tool_calls,
)

_FIXTURE_PATH = (
    Path(__file__).resolve().parents[2]
    / "tests"
    / "fixtures"
    / "llm_local_assistant_suite_es.json"
)


def test_fixture_structure_enums_and_zero_pii() -> None:
    data = json.loads(_FIXTURE_PATH.read_text(encoding="utf-8"))
    tools = {t["function"]["name"]: t["function"]["parameters"] for t in data["tools"]}
    assert len(tools) == 12
    assert len(data["scenarios"]) == 44

    by_track: dict[str, int] = {}
    seen_ids: set[str] = set()
    for sc in data["scenarios"]:
        sc_id = sc["id"]
        assert sc_id not in seen_ids
        seen_ids.add(sc_id)
        by_track[sc["track"]] = by_track.get(sc["track"], 0) + 1
        assert len(sc["turns"]) >= 1
        for turn in sc["turns"]:
            for exp in turn["expected_calls"]:
                name = exp["name"]
                assert name in tools, f"Unknown expected tool {name} in {sc_id}"
                props = tools[name]["properties"]
                for k, v in dict(exp.get("args_exact") or {}).items():
                    assert k in props, f"Unknown exact arg {k} in {sc_id}"
                    if "enum" in props[k]:
                        assert v in props[k]["enum"], f"Invalid enum {v} for {name}.{k}"
                for k, opts in dict(exp.get("args_any_of") or {}).items():
                    assert k in props, f"Unknown any_of arg {k} in {sc_id}"
                    if "enum" in props[k]:
                        for opt in opts:
                            assert opt in props[k]["enum"], f"Invalid opt {opt} for {name}.{k}"

    assert by_track == {
        "ha": 10,
        "music": 8,
        "todo": 8,
        "notes": 7,
        "multiturn": 6,
        "cross_domain": 2,
        "restraint": 3,
    }

    raw_text = _FIXTURE_PATH.read_text(encoding="utf-8")
    assert not re.search(r"@s\.whatsapp\.net|\+57|david|192\.168\.", raw_text, re.I)


def test_normalize_and_grade_parallel_order_independent() -> None:
    assert normalize_es("Frío  Mañana") == "frio manana"

    expected = [
        {
            "name": "todo_agregar",
            "args_exact": {"lista": "compras"},
            "args_contains": {"tarea": [["huevos"]]},
        },
        {
            "name": "todo_agregar",
            "args_exact": {"lista": "compras"},
            "args_contains": {"tarea": [["leche"]]},
        },
    ]
    actual_swapped = [
        ActualCall(
            "c1",
            "todo_agregar",
            {"lista": "compras", "tarea": "leche deslactosada"},
            True,
            "{}",
        ),
        ActualCall("c2", "todo_agregar", {"lista": "compras", "tarea": "huevos"}, True, "{}"),
    ]
    grade = grade_turn(expected, actual_swapped, "")
    assert grade.passed is True
    assert grade.matched_expected == 2
    assert grade.false_positives == 0


def test_grade_turn_rejects_false_positives_and_bad_json() -> None:
    restraint = grade_turn(
        [],
        [ActualCall("c1", "musica_reproducir", {"consulta": "x"}, True, "{}")],
        "Listo",
    )
    assert restraint.passed is False
    assert restraint.false_positives == 1

    ok_restraint = grade_turn([], [], "¡Hola! Todo muy bien por acá.")
    assert ok_restraint.passed is True

    bad_json = ActualCall("c1", "ha_control_luz", {}, False, "{broken")
    ok, reason = match_expected_call({"name": "ha_control_luz"}, bad_json)
    assert ok is False
    assert "invalid_json" in reason


def test_any_field_contains_and_parse_tool_calls() -> None:
    msg = {
        "tool_calls": [
            {
                "id": "call_abc",
                "type": "function",
                "function": {
                    "name": "nota_buscar",
                    "arguments": '{"consulta": "", "etiqueta": "viajes"}',
                },
            }
        ]
    }
    calls = parse_tool_calls(msg)
    assert len(calls) == 1
    assert calls[0].json_valid is True
    grade = grade_turn(
        [
            {
                "name": "nota_buscar",
                "args_any_field_contains": {
                    "fields": ["consulta", "etiqueta"],
                    "groups": [["viajes"]],
                },
            }
        ],
        calls,
        "",
    )
    assert grade.passed is True


def test_composite_score_monotonic() -> None:
    fast_accurate = compute_composite_score(
        scenario_pass_rate=1.0,
        tool_f1=1.0,
        multiturn_acc=1.0,
        restraint_acc=1.0,
        warm_median_s=4.0,
        warm_p95_s=8.0,
        multiturn_followup_median_s=3.5,
    )
    slow_inaccurate = compute_composite_score(
        scenario_pass_rate=0.5,
        tool_f1=0.6,
        multiturn_acc=0.3,
        restraint_acc=0.8,
        warm_median_s=18.0,
        warm_p95_s=30.0,
        multiturn_followup_median_s=15.0,
    )
    assert fast_accurate > 90.0
    assert slow_inaccurate < 40.0
