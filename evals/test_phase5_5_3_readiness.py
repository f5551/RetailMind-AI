"""Phase 5.5.3 — Server-Side Shared Quota, Concurrency, Restart Persistence & Fail-Closed Tests."""

from __future__ import annotations

import concurrent.futures
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from src.retailmind.agent.loop import RetailMindAgent, SYSTEM_INSTRUCTION
from src.retailmind.agent.quota_guard import PublicDemoQuotaGuard, QuotaExceededError
from src.retailmind.data.loader import DatasetManager

WORKSPACE_ROOT = Path(__file__).resolve().parent.parent


def test_daily_budget_exhaustion_utc_rollover_and_restart_persistence(tmp_path: Path) -> None:
    db = tmp_path / "quota.db"
    day1_ts = 1764806400.0  # 2025-12-04 00:00:00 UTC
    day2_ts = day1_ts + 86400.0 + 10.0

    g1 = PublicDemoQuotaGuard(db_path=db, daily_budget_usd=0.010, max_tasks_per_session_day=10, max_concurrent_tasks=3)
    g1.begin_task("t1", "s1", 0.004, now_ts=day1_ts)
    r1 = g1.reserve_call("t1", 0.004, now_ts=day1_ts)
    g1.settle_call(r1, 0.006)
    r2 = g1.reserve_call("t1", 0.004, now_ts=day1_ts)
    g1.settle_call(r2, 0.003)
    g1.end_task("t1")

    # Restart simulation: new PublicDemoQuotaGuard instance pointing to same SQLite DB
    g2 = PublicDemoQuotaGuard(db_path=db, daily_budget_usd=0.010, max_tasks_per_session_day=10, max_concurrent_tasks=3)
    assert g2.get_day_summary(now_ts=day1_ts)["spent_usd"] == pytest.approx(0.009, abs=1e-6)

    # Next reservation ($0.004) exceeds $0.010 -> blocked
    with pytest.raises(QuotaExceededError) as exc_info:
        g2.begin_task("t2", "s2", 0.004, now_ts=day1_ts + 60)
    assert exc_info.value.reason_code == "DAILY_BUDGET_EXHAUSTED"

    # UTC day rollover resets daily budget cleanly
    g2.begin_task("t3", "s2", 0.004, now_ts=day2_ts)
    g2.end_task("t3")


def test_concurrent_multi_session_budget_and_concurrency_cap(tmp_path: Path) -> None:
    db = tmp_path / "quota_conc.db"
    # Budget allows at most 2 reservations of $0.004 ($0.008 <= $0.009)
    guard = PublicDemoQuotaGuard(db_path=db, daily_budget_usd=0.009, max_tasks_per_session_day=10, max_concurrent_tasks=3, rate_limit_max_requests=50)

    def _worker(idx: int) -> bool:
        tid = f"task_{idx}"
        sid = f"sess_{idx}"
        try:
            guard.begin_task(tid, sid, 0.004)
            rid = guard.reserve_call(tid, 0.004)
            time.sleep(0.05)
            guard.settle_call(rid, 0.004)
            guard.end_task(tid)
            return True
        except QuotaExceededError:
            return False

    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
        outcomes = list(pool.map(_worker, range(6)))

    summary = guard.get_day_summary()
    assert summary["spent_usd"] + summary["reserved_usd"] <= 0.009 + 1e-9
    assert sum(1 for o in outcomes if o) <= 2


def test_session_daily_limit_rate_limit_and_unknown_cost_conservative(tmp_path: Path) -> None:
    db = tmp_path / "quota_lim.db"
    guard = PublicDemoQuotaGuard(
        db_path=db,
        daily_budget_usd=0.50,
        max_tasks_per_session_day=2,
        max_concurrent_tasks=3,
        rate_limit_window_seconds=60,
        rate_limit_max_requests=3,
        active_task_ttl_seconds=180,
    )
    ts = 1764806400.0
    # 2 tasks allowed for session s1
    guard.begin_task("t1", "s1", 0.004, now_ts=ts)
    r1 = guard.reserve_call("t1", 0.004, now_ts=ts)
    # Unknown cost (None) -> conservatively charged $0.004
    guard.settle_call(r1, None)
    guard.end_task("t1")
    assert guard.get_day_summary(now_ts=ts)["spent_usd"] == pytest.approx(0.004, abs=1e-6)

    guard.begin_task("t2", "s1", 0.004, now_ts=ts + 1)
    # Active task t2 must NOT be released prematurely after 10s (< 180s TTL)
    assert guard.get_day_summary(now_ts=ts + 10)["active_tasks"] == 1
    guard.end_task("t2")

    # 3rd task in same session s1 blocked
    with pytest.raises(QuotaExceededError) as e_sess:
        guard.begin_task("t3", "s1", 0.004, now_ts=ts + 2)
    assert e_sess.value.reason_code == "SESSION_DAILY_LIMIT_REACHED"

    # Rate limit triggers after 3 requests in 60s across sessions
    guard.begin_task("t4", "s2", 0.004, now_ts=ts + 3)
    guard.reserve_call("t4", 0.004, now_ts=ts + 3)
    guard.reserve_call("t4", 0.004, now_ts=ts + 4)
    with pytest.raises(QuotaExceededError) as e_rate:
        guard.reserve_call("t4", 0.004, now_ts=ts + 5)
    assert e_rate.value.reason_code == "RATE_LIMIT_EXCEEDED"
    guard.end_task("t4")


def test_fail_closed_blocks_external_llm_calls_on_guard_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RETAILMIND_DATA_DIR", str(tmp_path / "data"))
    sample_csv = WORKSPACE_ROOT / "sample_data" / "synthetic_sales.csv"
    DatasetManager.register_dataset("s553_fc", sample_csv, user_id="u553", force_test_mode=True)

    broken_guard = PublicDemoQuotaGuard(db_path=tmp_path / "data" / "quota.db")
    monkeypatch.setattr(broken_guard, "begin_task", MagicMock(side_effect=QuotaExceededError("QUOTA_GUARD_UNAVAILABLE", "DB locked")))

    mock_gen = MagicMock()
    agent = RetailMindAgent(
        api_key="dummy-offline-key",
        execution_transport="direct",
        quota_guard=broken_guard,
    )
    agent._client = SimpleNamespace(models=SimpleNamespace(generate_content=mock_gen))

    res = agent.run_task(
        user_query="What is total revenue?",
        session_id="s553_fc",
        user_id="u553",
        enable_memory=False,
        language="en",
    )
    assert res.stop_reason == "QUOTA_GUARD_UNAVAILABLE"
    assert mock_gen.call_count == 0
    assert "Dashboard" in res.final_answer


def test_ind_en_04_and_returns_instructions_present() -> None:
    assert "NEVER convert to EUR" in SYSTEM_INSTRUCTION
    assert "total_orders" in SYSTEM_INSTRUCTION
