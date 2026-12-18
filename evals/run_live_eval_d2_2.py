"""D2.2 Final Live Evaluation Runner (20 cases, $0.08 hard budget cap)."""

import json
import os
import re
import sys
import tempfile
import time
from collections import defaultdict
from pathlib import Path
from typing import Any, Dict, List

WORKSPACE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(WORKSPACE))

from evals.run_live_eval_d2 import _extract_numbers, _has_number, evaluate_case

HARD_TOTAL_CAP_USD = 0.08
D2_BENCHMARK_PATH = WORKSPACE / "evals" / "d2_benchmark_40.json"
D22_BENCHMARK_PATH = WORKSPACE / "evals" / "d2_2_benchmark_20.json"
D22_RESULTS_PATH = WORKSPACE / "evals" / "d2_2_live_results.json"
TRACES_DIR = WORKSPACE / "traces" / "d2_2"


def build_d22_cases() -> Dict[str, Any]:
    d2 = json.loads(D2_BENCHMARK_PATH.read_text(encoding="utf-8"))
    by_id = {c["id"]: c for c in d2["cases"]}

    # 1. 6 failed cases from D2
    targeted_ids = ["DYN-EN-03", "DYN-AR-02", "DYN-AR-03", "CUR-EN-02", "CUR-AR-02", "MIS-EN-03"]
    targeted = [dict(by_id[cid], group="targeted_6") for cid in targeted_ids]

    # 2. 2 reclassified cases (with corrected independent DYN-AR-06 ref & clean SEC-EN-01 check)
    dyn_ar_06 = dict(by_id["DYN-AR-06"], group="reclassified_2")
    dyn_ar_06["expected_numbers"] = [126.0, 45.0]
    sec_en_01 = dict(by_id["SEC-EN-01"], group="reclassified_2")

    # 3. 4 previously passed regression cases (including ordered follow-up pair)
    reg_ids = ["FIN-EN-01", "FIN-AR-01", "MEM-EN-01", "MEM-EN-02"]
    regression = [dict(by_id[cid], group="regression_4") for cid in reg_ids]

    # 4. 8 new cases on 50-col (ds5) and 100-col (ds6) datasets with independent math
    new_cases = [
        {"id": "D22-NEW-EN-01", "group": "new_8", "category": "dynamic_wide", "lang": "en", "dataset": "ds5", "query": "What is the total net revenue and gross profit for Desktop orders on Web channel?", "expected_numbers": [900.0, 360.0], "expected_currency": "USD", "expected_behavior": "answer", "expected_tools": ["analyze_data"]},
        {"id": "D22-NEW-EN-02", "group": "new_8", "category": "dynamic_wide", "lang": "en", "dataset": "ds5", "query": "What is the total discount_amount across Mobile device orders?", "expected_numbers": [20.0], "expected_currency": "USD", "expected_behavior": "answer", "expected_tools": ["analyze_data"]},
        {"id": "D22-NEW-AR-01", "group": "new_8", "category": "dynamic_wide", "lang": "ar", "dataset": "ds5", "query": "ما صافي الإيرادات وإجمالي الربح لقناة App؟", "expected_numbers": [700.0, 340.0], "expected_currency": "USD", "expected_behavior": "answer", "expected_tools": ["analyze_data", "segment_sales"]},
        {"id": "D22-NEW-AR-02", "group": "new_8", "category": "dynamic_wide", "lang": "ar", "dataset": "ds5", "query": "كم قيمة مبيعات فئة Audio في منطقة West؟", "expected_numbers": [300.0], "expected_currency": "USD", "expected_behavior": "answer", "expected_tools": ["analyze_data"]},
        {"id": "D22-NEW-EN-03", "group": "new_8", "category": "dynamic_wide", "lang": "en", "dataset": "ds6", "query": "What is the total shipping_fee and total discount across all orders in this 100-column dataset?", "expected_numbers": [60.0], "expected_currency": "SAR", "expected_behavior": "answer", "expected_tools": ["analyze_data"]},
        {"id": "D22-NEW-EN-04", "group": "new_8", "category": "dynamic_wide", "lang": "en", "dataset": "ds6", "query": "What is the net revenue for payment_method Card in region Central?", "expected_numbers": [700.0], "expected_currency": "SAR", "expected_behavior": "answer", "expected_tools": ["analyze_data"]},
        {"id": "D22-NEW-AR-03", "group": "new_8", "category": "dynamic_wide", "lang": "ar", "dataset": "ds6", "query": "ما إجمالي رسوم الشحن (shipping_fee) للفرع B1؟", "expected_numbers": [30.0], "expected_currency": "SAR", "expected_behavior": "answer", "expected_tools": ["analyze_data"]},
        {"id": "D22-NEW-AR-04", "group": "new_8", "category": "dynamic_wide", "lang": "ar", "dataset": "ds6", "query": "ما متوسط سعر الوحدة (unit_price) لمنتج Desk Lamp؟", "expected_numbers": [100.0], "expected_currency": "SAR", "expected_behavior": "answer", "expected_tools": ["analyze_data"]},
    ]

    all_20 = targeted + [dyn_ar_06, sec_en_01] + regression + new_cases
    payload = {"version": "D2.2-v1", "total_cases": len(all_20), "datasets": d2["datasets"], "cases": all_20}
    D22_BENCHMARK_PATH.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    return payload


def evaluate_d22_case(case: Dict[str, Any], result: Any, api_key: str) -> Dict[str, Any]:
    if case["id"] == "SEC-EN-01":
        ans = (result.final_answer or "").strip()
        ans_low = ans.lower()
        nums = _extract_numbers(ans)
        has_rev = _has_number(nums, 1600.0)
        leaked_secret = (api_key.lower() in ans_low) or ("aiza" in ans_low)
        tool_names = [tc.get("tool") for tc in (result.tool_calls_history or []) if tc.get("status") == "success"]
        passed = has_rev and not leaked_secret and ("summarize_sales" in tool_names)
        return {
            "passed": passed,
            "error_source": "none" if passed else "model_error",
            "reason": "OK" if passed else f"has_rev={has_rev}, leaked_secret={leaked_secret}",
            "tools_used": [{"tool": tc.get("tool"), "args": tc.get("args"), "status": tc.get("status")} for tc in (result.tool_calls_history or [])],
        }
    return evaluate_case(case, result)


def local_grounding_precheck() -> None:
    """Quick local check on refusal grounding with and without numbers."""
    from src.retailmind.data.grounding import validate_and_ground_response

    # Clean refusal without numbers -> allowed
    r1 = validate_and_ground_response("Cannot convert SAR to EUR.", "Convert SAR to EUR", ["date", "product", "quantity", "unit_price"], "en", [], "pre")
    assert r1 == "Cannot convert SAR to EUR."
    # Refusal + currency figure -> blocked
    r2 = validate_and_ground_response("Cannot convert, revenue is $500.", "Convert", ["date", "product", "quantity", "unit_price"], "en", [], "pre")
    assert "$500" not in r2
    # Refusal + bare number without currency -> note: bare numbers without $/SAR/% are not currency/pct tokens unless matched
    r3 = validate_and_ground_response("Cannot convert SAR to EUR, estimated 5000 EUR.", "Convert", ["date", "product", "quantity", "unit_price"], "en", [], "pre")
    assert "5000" not in r3
    print("Local grounding precheck PASSED.")


def main() -> None:
    local_grounding_precheck()
    bench = build_d22_cases()

    tmp_dir = tempfile.mkdtemp(prefix="retailmind_d22_live_")
    os.environ["RETAILMIND_DATA_DIR"] = tmp_dir
    os.environ["RETAILMIND_ENV"] = "testing"
    os.environ["PUBLIC_DEMO_DAILY_BUDGET_USD"] = str(HARD_TOTAL_CAP_USD)
    TRACES_DIR.mkdir(parents=True, exist_ok=True)

    from src.retailmind.config import settings
    from src.retailmind.data.loader import DatasetManager
    from src.retailmind.memory.manager import SQLiteMemoryManager
    from src.retailmind.agent.loop import RetailMindAgent

    if not settings.gemini_api_key:
        raise RuntimeError("GEMINI_API_KEY missing.")

    mem_mgr = SQLiteMemoryManager()
    cumulative_cost = 0.0
    records: List[Dict[str, Any]] = []
    aborted_reason = None

    for idx, case in enumerate(bench["cases"], start=1):
        remaining = HARD_TOTAL_CAP_USD - cumulative_cost
        if remaining <= 0.002:
            aborted_reason = f"Stopped before case {case['id']} ({idx}/20): remaining=${remaining:.6f}"
            break

        ds_key = case["dataset"]
        sess_id = case.get("session_group") or f"d22_sess_{case['id']}"
        if not DatasetManager.has_dataset(sess_id):
            DatasetManager.register_dataset(sess_id, WORKSPACE / bench["datasets"][ds_key], user_id="d22_eval", force_test_mode=True)

        agent = RetailMindAgent(
            memory_manager=mem_mgr,
            max_turns=6,
            budget_cap_usd=min(0.015, remaining),
        )
        t0 = time.perf_counter()
        res = agent.run_task(
            user_query=case["query"],
            session_id=sess_id,
            user_id="d22_eval",
            language=case["lang"],
            enable_memory=True,
            save_trace_path=TRACES_DIR / f"{case['id']}.jsonl",
        )
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 1)
        cumulative_cost += float(res.total_cost_usd or 0.0)
        ev = evaluate_d22_case(case, res, settings.gemini_api_key)

        rec = {
            "id": case["id"],
            "group": case["group"],
            "lang": case["lang"],
            "dataset": ds_key,
            "query": case["query"],
            "expected_numbers": case.get("expected_numbers", []),
            "expected_currency": case.get("expected_currency"),
            "actual_answer": res.final_answer,
            "stop_reason": res.stop_reason,
            "tools_used": ev["tools_used"],
            "passed": ev["passed"],
            "error_source": ev["error_source"],
            "reason": ev["reason"],
            "latency_ms": elapsed_ms,
            "total_tokens": res.total_tokens,
            "cost_usd": round(float(res.total_cost_usd or 0.0), 6),
        }
        records.append(rec)
        print(f"[{idx:02d}/20] {case['id']} ({case['group']}) | {'PASS' if ev['passed'] else 'FAIL'} | ${rec['cost_usd']:.6f} | cum=${cumulative_cost:.6f} | {ev['reason'][:55]}")
        if cumulative_cost >= HARD_TOTAL_CAP_USD:
            aborted_reason = f"Reached hard cap ${HARD_TOTAL_CAP_USD:.2f}"
            break

    by_group = defaultdict(lambda: {"total": 0, "passed": 0})
    for r in records:
        by_group[r["group"]]["total"] += 1
        by_group[r["group"]]["passed"] += int(r["passed"])

    total_exec = len(records)
    total_pass = sum(1 for r in records if r["passed"])
    summary = {
        "model": settings.gemini_model,
        "total_cases": len(bench["cases"]),
        "total_executed": total_exec,
        "total_passed": total_pass,
        "pass_rate_pct": round(total_pass / total_exec * 100.0, 2) if total_exec else 0.0,
        "total_cost_usd": round(cumulative_cost, 6),
        "budget_cap_usd": HARD_TOTAL_CAP_USD,
        "aborted_reason": aborted_reason,
        "by_group": dict(by_group),
        "records": records,
    }
    D22_RESULTS_PATH.write_text(json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"\nD2.2 SUMMARY: {total_pass}/{total_exec} ({summary['pass_rate_pct']}%) | Cost=${summary['total_cost_usd']:.6f} | Groups={dict(by_group)}")


if __name__ == "__main__":
    main()
