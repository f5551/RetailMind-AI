"""Phase 4.6.3 — Single Live Verification of Q4 After Phase 4.6.2 Grounding Fix.

Features:
- Uses google-genai `HttpOptions(timeout=30000, retry_options=HttpRetryOptions(attempts=1))`.
- Enforces 30s per-call timeout and 120s overall task timeout.
- Disables automatic retries in eval runner.
- Saves partial logs and results incrementally after every turn (even on timeout/exception).
- Accounts for prior cancelled attempt's conservative cost ($0.0048) against the $0.02 cumulative cap.
- Supports `--test-timeout-local` to verify timeout handling offline without any API calls.
"""

from __future__ import annotations

import argparse
import asyncio
import concurrent.futures
import json
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, List
from unittest.mock import MagicMock

WORKSPACE_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(WORKSPACE_ROOT))

from google import genai
from google.genai import types

from evals.run_live_eval_4_6 import WORST_CASE_NEXT_CALL_USD
from src.retailmind.agent.cost_meter import BudgetExceededError, CostTracker
from src.retailmind.agent.loop import RetailMindAgent
from src.retailmind.config import settings
from src.retailmind.memory.manager import SQLiteMemoryManager

OUT_PATH = Path(__file__).resolve().parent / "phase4_6_3_q4_live_retest.json"
TRACE_PATH = WORKSPACE_ROOT / "traces" / "live_4_6_3_q4_retest.jsonl"

CUMULATIVE_CAP_USD = 0.02
PRIOR_CANCELLED_EST_USD = 0.0048  # Turn 1 ($0.000768) + conservative unreturned Turn 2 ($0.0040)
PER_CALL_TIMEOUT_S = 30.0
TOTAL_TASK_TIMEOUT_S = 120.0


def _save_partial_state(out_path: Path, state: Dict[str, Any]) -> None:
    out_path.write_text(json.dumps(state, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def run_q4_retest(
    per_call_timeout_s: float = PER_CALL_TIMEOUT_S,
    total_task_timeout_s: float = TOTAL_TASK_TIMEOUT_S,
    local_timeout_test: bool = False,
    out_path: Path = OUT_PATH,
    trace_path: Path = TRACE_PATH,
) -> Dict[str, Any]:
    remaining_cap = round(CUMULATIVE_CAP_USD - PRIOR_CANCELLED_EST_USD, 6)
    if remaining_cap < WORST_CASE_NEXT_CALL_USD:
        raise RuntimeError(
            f"Remaining cumulative budget ${remaining_cap:.6f} < worst-case next call ${WORST_CASE_NEXT_CALL_USD:.4f}."
        )

    if not local_timeout_test and (not settings.gemini_api_key or settings.gemini_api_key == "your_gemini_api_key_here"):
        raise RuntimeError("GEMINI_API_KEY is missing.")

    query = "قارن مبيعات يناير وفبراير 2026."
    session_id = "live463_q4_retest_v2" if not local_timeout_test else "local_timeout_test_463"
    partial_turns: List[Dict[str, Any]] = []
    raw_texts: List[str] = []
    cost_tracker_local = CostTracker(budget_cap_usd=remaining_cap)

    state: Dict[str, Any] = {
        "phase": "4.6.3_q4_live_retest" if not local_timeout_test else "4.6.3_local_timeout_test",
        "model_id": settings.gemini_model,
        "session_id": session_id,
        "query": query,
        "cumulative_cap_usd": CUMULATIVE_CAP_USD,
        "prior_cancelled_attempt_est_usd": PRIOR_CANCELLED_EST_USD,
        "remaining_budget_cap_usd": remaining_cap,
        "per_call_timeout_s": per_call_timeout_s,
        "total_task_timeout_s": total_task_timeout_s,
        "retries_disabled": True,
        "status": "IN_PROGRESS",
        "partial_turns": partial_turns,
    }
    _save_partial_state(out_path, state)

    t0 = time.perf_counter()
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
        mem_mgr = SQLiteMemoryManager(db_path=Path(td) / "retest_463.db")
        try:
            agent = RetailMindAgent(
                api_key="mock-local-only" if local_timeout_test else settings.gemini_api_key,
                model_id=settings.gemini_model,
                max_turns=settings.max_turns,
                budget_cap_usd=remaining_cap,
                execution_transport="direct" if local_timeout_test else "mcp",
                memory_manager=mem_mgr,
            )

            if local_timeout_test:
                def slow_mock(*args: Any, **kwargs: Any) -> Any:
                    time.sleep(per_call_timeout_s + 1.0)
                    return MagicMock()

                orig_generate = slow_mock
            else:
                # Configure explicit 30s HTTP timeout (ms) and disable SDK automatic retries (attempts=1)
                agent._client = genai.Client(
                    api_key=settings.gemini_api_key,
                    http_options=types.HttpOptions(
                        timeout=int(per_call_timeout_s * 1000),
                        retry_options=types.HttpRetryOptions(attempts=1),
                    ),
                )
                orig_generate = agent.client.models.generate_content

            turn_idx = 0

            def guarded_no_retry_generate(*args: Any, **kwargs: Any) -> Any:
                nonlocal turn_idx
                turn_idx += 1

                # Pre-call remaining budget check
                rem = remaining_cap - cost_tracker_local.cumulative_cost_usd
                if rem < WORST_CASE_NEXT_CALL_USD:
                    raise BudgetExceededError(
                        f"Pre-call budget stop: remaining ${rem:.6f} < worst-case ${WORST_CASE_NEXT_CALL_USD:.4f}."
                    )

                # Per-call hard wall-clock timeout (disables loop.py 429/503 retries by raising TimeoutError)
                pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)
                fut = pool.submit(orig_generate, *args, **kwargs)
                try:
                    resp = fut.result(timeout=per_call_timeout_s)
                except concurrent.futures.TimeoutError as te:
                    pool.shutdown(wait=False, cancel_futures=True)
                    partial_turns.append({
                        "turn": turn_idx,
                        "status": "TIMEOUT",
                        "elapsed_s": round(time.perf_counter() - t0, 3),
                    })
                    _save_partial_state(out_path, state)
                    raise TimeoutError(f"PER_CALL_TIMEOUT_EXCEEDED ({per_call_timeout_s}s) on turn {turn_idx}") from te
                except Exception as exc:
                    pool.shutdown(wait=False, cancel_futures=True)
                    partial_turns.append({
                        "turn": turn_idx,
                        "status": "API_ERROR",
                        "error": str(exc),
                        "elapsed_s": round(time.perf_counter() - t0, 3),
                    })
                    _save_partial_state(out_path, state)
                    # Prevent loop.py from sleeping/retrying on 429/503 in this eval
                    if "429" in str(exc) or "503" in str(exc) or "RESOURCE_EXHAUSTED" in str(exc):
                        raise RuntimeError(f"EVAL_NO_RETRY_ABORT: {exc}") from exc
                    raise
                else:
                    pool.shutdown(wait=False)

                tc_info = None
                if getattr(resp, "usage_metadata", None) is not None:
                    tc_info = cost_tracker_local.record_usage(turn_idx, resp.usage_metadata)

                txt = ""
                try:
                    if not getattr(resp, "function_calls", None) and getattr(resp, "text", None):
                        txt = resp.text
                        raw_texts.append(txt)
                except Exception:
                    pass

                partial_turns.append({
                    "turn": turn_idx,
                    "status": "OK",
                    "has_function_calls": bool(getattr(resp, "function_calls", None)),
                    "turn_cost_usd": round(tc_info.turn_cost_usd, 6) if tc_info else 0.0,
                    "cumulative_new_usd": round(cost_tracker_local.cumulative_cost_usd, 6),
                    "elapsed_s": round(time.perf_counter() - t0, 3),
                })
                _save_partial_state(out_path, state)
                return resp

            agent.client.models.generate_content = guarded_no_retry_generate  # type: ignore[method-assign]

            async def _run_with_task_timeout() -> Any:
                return await asyncio.wait_for(
                    agent._run_task_async(
                        user_query=query,
                        session_id=session_id,
                        user_id="live_eval_463",
                        csv_path=WORKSPACE_ROOT / "sample_data" / "synthetic_sales.csv",
                        approval_callback=None,
                        save_trace_path=trace_path,
                        enable_memory=True,
                        language="ar",
                    ),
                    timeout=total_task_timeout_s,
                )

            res = asyncio.run(_run_with_task_timeout())
            elapsed_s = round(time.perf_counter() - t0, 3)

            raw_model_answer = raw_texts[-1] if raw_texts else ""
            guard_decision = (
                "ACCEPTED_ORIGINAL"
                if (raw_model_answer and res.final_answer == raw_model_answer)
                else "FALLBACK_OR_NORMALIZED_BY_GUARD"
            )
            cost_sum = res.cost_summary or {}
            state.update({
                "status": "COMPLETED",
                "stop_reason": res.stop_reason,
                "turns_executed": res.turns_executed,
                "tools_used": [
                    {
                        "tool": tc.get("tool"),
                        "args": tc.get("args"),
                        "status": tc.get("status"),
                        "observation": tc.get("observation"),
                    }
                    for tc in res.tool_calls_history
                ],
                "raw_model_answer": raw_model_answer,
                "final_guarded_answer": res.final_answer,
                "guard_decision": guard_decision,
                "input_tokens": cost_sum.get("total_prompt_tokens", 0),
                "output_tokens": cost_sum.get("total_candidates_tokens", 0),
                "thinking_tokens": cost_sum.get("total_thinking_tokens", 0),
                "cached_tokens": cost_sum.get("total_cached_tokens", 0),
                "total_tokens": res.total_tokens,
                "latency_seconds": elapsed_s,
                "new_attempt_estimated_usd": round(res.total_cost_usd, 6),
                "total_with_prior_cancelled_est_usd": round(PRIOR_CANCELLED_EST_USD + res.total_cost_usd, 6),
                "trace_path": str(trace_path),
            })
            _save_partial_state(out_path, state)
            return state
        except Exception as exc:
            state.update({
                "status": "FAILED_OR_TIMEOUT",
                "error": str(exc),
                "latency_seconds": round(time.perf_counter() - t0, 3),
                "new_attempt_estimated_usd": round(cost_tracker_local.cumulative_cost_usd, 6),
            })
            _save_partial_state(out_path, state)
            return state
        finally:
            mem_mgr.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="Phase 4.6.3 Q4 Single Live Retest with Timeouts")
    parser.add_argument("--test-timeout-local", action="store_true", help="Test timeout handling locally without API calls")
    args = parser.parse_args()

    if args.test_timeout_local:
        with tempfile.TemporaryDirectory() as td:
            res = run_q4_retest(
                per_call_timeout_s=0.5,
                total_task_timeout_s=10.0,
                local_timeout_test=True,
                out_path=Path(td) / "local_timeout.json",
                trace_path=Path(td) / "local_timeout.jsonl",
            )
            print("LOCAL_TIMEOUT_TEST:", res["status"], res.get("stop_reason"), res.get("partial_turns"))
            assert res["stop_reason"] == "ERROR"
            assert res["partial_turns"][0]["status"] == "TIMEOUT"
            assert res["latency_seconds"] < 10.0
        return

    res = run_q4_retest()
    print(
        "Q4_LIVE_RETEST:",
        res.get("status"),
        "| Stop:",
        res.get("stop_reason"),
        "| Guard:",
        res.get("guard_decision"),
        "| NewUSD:",
        res.get("new_attempt_estimated_usd"),
        "| Sec:",
        res.get("latency_seconds"),
    )


if __name__ == "__main__":
    main()
