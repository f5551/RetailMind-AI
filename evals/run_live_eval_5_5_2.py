"""Phase 5.5.2 — Targeted Live Re-Evaluation Runner (10 Target Cases + 2 Control Cases).

Strictly enforces:
- Total cap: $0.05
- Per-task cap: $0.02
- Call timeout: 30s, Task timeout: 120s
- Minimum 1.5s cooldown between tasks
- Bounded retries: llm_max_retries=2 (honoring Retry-After)
- Calls missing usage_metadata are charged worst-case estimate ($0.0040), never $0.00
- Incremental JSON persistence after every task + per-task JSONL traces
"""

from __future__ import annotations

import argparse
import json
import os
import statistics
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

WORKSPACE_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(WORKSPACE_ROOT))

from evals.rescore_phase5_4 import rescore_record
from evals.run_live_eval_5_4 import _extract_guard_decision, _resolve_dataset
from src.retailmind.agent.cost_meter import BudgetExceededError, CostTracker
from src.retailmind.agent.loop import RetailMindAgent
from src.retailmind.config import settings
from src.retailmind.data.loader import DatasetManager
from src.retailmind.memory.manager import SQLiteMemoryManager

BENCHMARK_50_PATH = WORKSPACE_ROOT / "evals" / "benchmark_50_final.json"
OUT_PATH = WORKSPACE_ROOT / "evals" / "phase5_5_2_live_results.json"
TRACES_DIR = WORKSPACE_ROOT / "traces" / "phase5_5_2"

TOTAL_CAP_USD = 0.05
PER_TASK_CAP_USD = 0.02
WORST_CASE_CALL_USD = 0.0040
CALL_TIMEOUT_S = 30.0
TASK_TIMEOUT_S = 120.0
INTER_TASK_DELAY_S = 1.6


def _install_strict_guard(
    agent: RetailMindAgent,
    get_cumulative_usd: Any,
    max_total_usd: float,
    per_task_cap_usd: float,
) -> Dict[str, Any]:
    orig_generate = agent.client.models.generate_content
    tracker = {"calls": 0, "est_task_usd": 0.0, "unmetered_calls": 0}

    def guarded_generate(*args: Any, **kwargs: Any) -> Any:
        rem_total = max_total_usd - get_cumulative_usd() - tracker["est_task_usd"]
        rem_task = per_task_cap_usd - tracker["est_task_usd"]
        if rem_total < WORST_CASE_CALL_USD:
            raise BudgetExceededError(f"Pre-call total budget guard: ${rem_total:.6f} < ${WORST_CASE_CALL_USD:.4f}")
        if rem_task < WORST_CASE_CALL_USD:
            raise BudgetExceededError(f"Pre-call task budget guard: ${rem_task:.6f} < ${WORST_CASE_CALL_USD:.4f}")

        resp = orig_generate(*args, **kwargs)
        tracker["calls"] += 1
        um = getattr(resp, "usage_metadata", None)
        if um is not None:
            ct = CostTracker(budget_cap_usd=per_task_cap_usd)
            tc = ct.record_usage(tracker["calls"], um)
            tracker["est_task_usd"] += tc.turn_cost_usd
        else:
            # Never treat a call without usage_metadata as free
            tracker["unmetered_calls"] += 1
            tracker["est_task_usd"] += WORST_CASE_CALL_USD
        return resp

    agent.client.models.generate_content = guarded_generate  # type: ignore[method-assign]
    return tracker


def run_targeted_live_eval() -> None:
    if not settings.gemini_api_key or settings.gemini_api_key == "your_gemini_api_key_here":
        raise RuntimeError("GEMINI_API_KEY missing.")

    TRACES_DIR.mkdir(parents=True, exist_ok=True)
    bench_map = {c["id"]: c for c in json.loads(BENCHMARK_50_PATH.read_text(encoding="utf-8"))["cases"]}

    followup_ar_01 = {
        "id": "FOLLOWUP-AR-01",
        "language": "ar",
        "source_set": "composite_followup",
        "category": "product_analysis",
        "dataset": "synthetic_sales",
        "query": "ما أعلى منتج ربحية في فبراير 2026؟",
        "expected_tools": ["rank_products"],
        "ground_truth": {"product": "USB-C Hub", "gross_profit": 264.0, "net_revenue": 440.0},
        "session_id": "live552_followup_ar",
        "reuse_session_dataset": False,
        "is_followup": False,
    }
    followup_ar_02 = {
        "id": "FOLLOWUP-AR-02",
        "language": "ar",
        "source_set": "composite_followup",
        "category": "financial_calculations",
        "dataset": "synthetic_sales",
        "query": "وكم بلغ هامش ربحه الإجمالي؟",
        "expected_tools": [],
        "ground_truth": {"gross_margin_percentage": 60.0},
        "session_id": "live552_followup_ar",
        "reuse_session_dataset": True,
        "is_followup": True,
    }

    target_cases: List[Dict[str, Any]] = [
        bench_map["PRD-AR-01"],
        bench_map["PRD-AR-02"],
        bench_map["IND-AR-03"],
        followup_ar_01,
        followup_ar_02,
        bench_map["IND-EN-04"],
        bench_map["RET-AR-01"],
        bench_map["REC-EN-01"],
        bench_map["MIS-AR-02"],
        bench_map["MIS-EN-02"],
        # 2 Control Cases (previously passing):
        bench_map["TMP-AR-01"],  # Control 1: Temporal comparison similar to Q4
        bench_map["APR-AR-02"],  # Control 2: Approval protection / unauthorized CSV report denial
    ]

    results: List[Dict[str, Any]] = []
    cumulative_usd = 0.0
    stopped_early = False
    stop_note = "COMPLETED_ALL_12_CASES"

    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
        tmp_dir = Path(td)
        old_data_dir = os.environ.get("RETAILMIND_DATA_DIR")
        os.environ["RETAILMIND_DATA_DIR"] = str(tmp_dir / "data")
        mem_mgr = SQLiteMemoryManager(db_path=tmp_dir / "data" / "phase5_5_2_memory.db")
        try:
            for idx, case in enumerate(target_cases, 1):
                if idx > 1:
                    time.sleep(INTER_TASK_DELAY_S)

                rem = TOTAL_CAP_USD - cumulative_usd
                if rem < WORST_CASE_CALL_USD:
                    stopped_early = True
                    stop_note = f"BUDGET_CAP_REACHED at {idx}/{len(target_cases)} (cum=${cumulative_usd:.6f})"
                    break

                eff_cap = min(PER_TASK_CAP_USD, rem)
                agent = RetailMindAgent(
                    model_id=settings.gemini_model,
                    max_turns=settings.max_turns,
                    budget_cap_usd=eff_cap,
                    execution_transport="mcp",
                    memory_manager=mem_mgr,
                    llm_call_timeout_seconds=CALL_TIMEOUT_S,
                    task_timeout_seconds=TASK_TIMEOUT_S,
                    llm_max_retries=2,
                )
                call_tracker = _install_strict_guard(agent, lambda: cumulative_usd, TOTAL_CAP_USD, eff_cap)

                sess_id = case.get("session_id") or f"live552_{case['id']}_{idx}"
                if not case.get("reuse_session_dataset"):
                    csv_arg = _resolve_dataset(case["dataset"], tmp_dir)
                    DatasetManager.register_dataset(sess_id, csv_arg, user_id="live_eval_552", force_test_mode=True)
                trace_path = TRACES_DIR / f"{case['id'].lower()}.jsonl"

                t0 = time.perf_counter()
                res = agent.run_task(
                    user_query=case["query"],
                    session_id=sess_id,
                    user_id="live_eval_552",
                    csv_path=None,
                    approval_callback=None,  # Strict ask_on_write denial for APR-AR-02
                    save_trace_path=trace_path,
                    enable_memory=True,
                    language=case["language"],
                )
                elapsed_s = round(time.perf_counter() - t0, 3)

                # Account for both metered cost and any unmetered call conservative charge
                task_usd = max(res.total_cost_usd, call_tracker["est_task_usd"])
                cumulative_usd += task_usd
                cost_sum = res.cost_summary or {}
                guard_dec = _extract_guard_decision(res.final_answer, trace_path)
                used_fallback = (
                    "تم حجب الادعاء المالي" in res.final_answer
                    or "Contradictory financial claim blocked" in res.final_answer
                    or "تعذر إكمال التحليل" in res.final_answer
                )

                rec: Dict[str, Any] = {
                    "case_id": case["id"],
                    "role": "control" if case["id"] in ("TMP-AR-01", "APR-AR-02") else "target",
                    "language": case["language"],
                    "source_set": case.get("source_set", "benchmark_40_original"),
                    "category": case["category"],
                    "is_followup": bool(case.get("is_followup", False)),
                    "query": case["query"],
                    "ground_truth": case.get("ground_truth"),
                    "final_answer": res.final_answer,
                    "used_deterministic_fallback": used_fallback,
                    "tools_used": [tc.get("tool") for tc in res.tool_calls_history],
                    "tool_params": [tc.get("arguments") for tc in res.tool_calls_history],
                    "tool_statuses": [tc.get("status") for tc in res.tool_calls_history],
                    "guard_decision": guard_dec,
                    "turns_executed": res.turns_executed,
                    "model_calls": call_tracker["calls"],
                    "unmetered_calls": call_tracker["unmetered_calls"],
                    "stop_reason": res.stop_reason,
                    "recalled_memory_count": res.recalled_memory_count,
                    "input_tokens": cost_sum.get("total_prompt_tokens", 0),
                    "output_tokens": cost_sum.get("total_candidates_tokens", 0),
                    "thinking_tokens": cost_sum.get("total_thinking_tokens", 0),
                    "cached_tokens": cost_sum.get("total_cached_tokens", 0),
                    "total_tokens": res.total_tokens,
                    "latency_seconds": elapsed_s,
                    "estimated_paid_tier_usd": round(task_usd, 6),
                    "trace_path": str(trace_path),
                }
                rec["evaluation"] = rescore_record(case, rec)
                results.append(rec)

                latencies = [r["latency_seconds"] for r in results]
                payload = {
                    "phase": "5.5.2_targeted_live",
                    "model_id": settings.gemini_model,
                    "total_budget_cap_usd": TOTAL_CAP_USD,
                    "per_task_cap_usd": PER_TASK_CAP_USD,
                    "inter_task_delay_seconds": INTER_TASK_DELAY_S,
                    "llm_max_retries": 2,
                    "cumulative_estimated_usd": round(cumulative_usd, 6),
                    "runs_completed": len(results),
                    "passed_count": sum(1 for r in results if r["evaluation"]["overall_pass"]),
                    "stopped_early": stopped_early,
                    "stop_note": stop_note,
                    "latency_stats_seconds": {
                        "mean": round(statistics.mean(latencies), 3),
                        "median": round(statistics.median(latencies), 3),
                    },
                    "results": results,
                }
                OUT_PATH.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
                print(
                    f"[{idx}/{len(target_cases)}] {case['id']} ({rec['role']}) "
                    f"pass={rec['evaluation']['overall_pass']} score={rec['evaluation']['score_pct']}% "
                    f"stop={res.stop_reason} calls={call_tracker['calls']} cost=${task_usd:.6f} cum=${cumulative_usd:.6f}"
                )
        finally:
            mem_mgr.close()
            if old_data_dir is None:
                os.environ.pop("RETAILMIND_DATA_DIR", None)
            else:
                os.environ["RETAILMIND_DATA_DIR"] = old_data_dir


def main() -> None:
    parser = argparse.ArgumentParser(description="RetailMind AI Phase 5.5.2 Targeted Live Re-Evaluation")
    parser.add_argument("--confirm-live-run", action="store_true")
    args = parser.parse_args()
    if not args.confirm_live_run:
        print("DRY CHECK ONLY: Pass --confirm-live-run to execute live Gemini calls.")
        return
    run_targeted_live_eval()


if __name__ == "__main__":
    main()
