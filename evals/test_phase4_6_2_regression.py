"""Phase 4.6.2 — Regression Tests for Live Q4 Compare-Periods Grounding & Temp Cleanup.

Runs 100% locally with ZERO Gemini API calls and external network blocked.
"""

from __future__ import annotations

import json
import socket
import sys
import tempfile
from pathlib import Path
from typing import Any, Dict, List

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest

from src.retailmind.data.grounding import find_financial_contradictions, validate_and_ground_response
from src.retailmind.memory.manager import SQLiteMemoryManager

EVALS_DIR = Path(__file__).resolve().parent
TRACES_DIR = Path(__file__).resolve().parent.parent / "traces"
MINI6_RESULTS_PATH = EVALS_DIR / "phase4_6_1_live_mini_results.json"
COLS = ["order_id", "date", "product", "category", "quantity", "unit_price", "unit_cost", "region"]


@pytest.fixture(autouse=True)
def _block_external_network(monkeypatch: pytest.MonkeyPatch) -> None:
    """Block external network connections (allow loopback) and clear GEMINI_API_KEY."""
    monkeypatch.setenv("GEMINI_API_KEY", "")
    orig_connect = socket.socket.connect
    orig_connect_ex = socket.socket.connect_ex

    def _is_loopback(address: Any) -> bool:
        return isinstance(address, tuple) and len(address) >= 1 and address[0] in ("127.0.0.1", "::1", "localhost")

    def _guarded_connect(self: socket.socket, address: Any) -> Any:
        if not _is_loopback(address):
            raise RuntimeError(f"NETWORK_BLOCKED: External connection to {address} forbidden.")
        return orig_connect(self, address)

    def _guarded_connect_ex(self: socket.socket, address: Any) -> Any:
        if not _is_loopback(address):
            raise RuntimeError(f"NETWORK_BLOCKED: External connection to {address} forbidden.")
        return orig_connect_ex(self, address)

    monkeypatch.setattr(socket.socket, "connect", _guarded_connect)
    monkeypatch.setattr(socket.socket, "connect_ex", _guarded_connect_ex)


def _load_trace_obs(trace_name: str) -> List[Dict[str, Any]]:
    p = TRACES_DIR / trace_name
    events = [json.loads(l) for l in p.read_text(encoding="utf-8").splitlines() if l.strip()]
    return [
        {"tool": e["data"]["call"]["tool"], "status": e["data"]["call"]["status"], "observation": e["data"]["observation"]}
        for e in events
        if e["event_type"] == "tool_execution"
    ]


def test_replay_saved_6_live_records_and_cost_reconciliation() -> None:
    """Re-verify all 6 saved live records locally and reconcile USD cost from token counts."""
    data = json.loads(MINI6_RESULTS_PATH.read_text(encoding="utf-8"))
    results = data["results"]
    assert len(results) == 6

    total_reconciled = 0.0
    for rec in results:
        cid = rec["case_id"]
        in_tok = rec["input_tokens"]
        cached_tok = rec["cached_tokens"]
        out_tok = rec["output_tokens"]
        expected_usd = ((in_tok - cached_tok) * 0.25 + cached_tok * 0.025 + out_tok * 1.50) / 1_000_000.0
        assert rec["estimated_paid_tier_usd"] == pytest.approx(expected_usd, abs=1e-8)
        total_reconciled += expected_usd

        # Re-run Q1, Q2, Q3, Q5, Q6 saved answers through updated grounding guard
        if cid != "MINI6-Q4":
            trace_file = Path(rec["trace_path"]).name
            hist = _load_trace_obs(trace_file)
            out = validate_and_ground_response(
                rec["final_answer"], rec["query"], COLS, rec["language"], hist, active_session_id=f"live461_{cid.lower()}"
            )
            assert out == rec["final_answer"]

    assert data["total_estimated_usd"] == pytest.approx(total_reconciled, abs=1e-6)


def test_q4_compare_periods_bilingual_and_negative_cases() -> None:
    """Verify Q4 Arabic/English passes while reversed, wrong-period, wrong-sign, and zero-base are rejected."""
    hist_q4 = _load_trace_obs("live_4_6_1_mini6-q4.jsonl")
    obs_q4 = hist_q4[0]["observation"]

    # 1. Previously failing two-sentence Arabic comparison now PASSES
    ar_two = (
        "بلغت مبيعات يناير 2026 $1,355.00 وفبراير 2026 $1,590.00. "
        "ارتفعت المبيعات في فبراير مقارنة بيناير بمقدار $235.00 بنسبة 17.34%."
    )
    assert validate_and_ground_response(ar_two, "قارن مبيعات يناير وفبراير 2026.", COLS, "ar", hist_q4, active_session_id="live461_q4") == ar_two

    # 2. English comparison phrasings PASS
    en_cmp = (
        "January 2026 revenue was $1,355.00 and February 2026 revenue was $1,590.00. "
        "From January 2026 to February 2026, revenue increased by $235.00 (17.34% growth)."
    )
    assert validate_and_ground_response(en_cmp, "Compare Jan and Feb 2026", COLS, "en", hist_q4, active_session_id="live461_q4") == en_cmp

    en_cmp_vs = "In February 2026 compared to January 2026, revenue grew by $235.00 (17.34%)."
    assert validate_and_ground_response(en_cmp_vs, "Compare Jan and Feb 2026", COLS, "en", hist_q4, active_session_id="live461_q4") == en_cmp_vs

    # 3. Reversed direction ("from Feb to Jan grew +$235.00 / 17.34%") -> REJECTED
    rev_ar = "من فبراير 2026 إلى يناير 2026 ارتفعت المبيعات بمقدار $235.00 بنسبة 17.34%."
    res_rev = validate_and_ground_response(rev_ar, "قارن", COLS, "ar", hist_q4, active_session_id="live461_q4")
    assert res_rev != rev_ar
    assert "$1,355.00" in res_rev and "$1,590.00" in res_rev and "$235.00" in res_rev

    # 4. Wrong periods ("from Feb to Mar grew $235.00") -> REJECTED
    wrong_per = "From February 2026 to March 2026, revenue increased by $235.00 (17.34%)."
    assert validate_and_ground_response(wrong_per, "Compare", COLS, "en", hist_q4, active_session_id="live461_q4") != wrong_per

    # 5. Wrong sign (-$235.00 or -17.34% when positive) -> REJECTED
    wrong_sign = "From January 2026 to February 2026, revenue changed by -$235.00 (-17.34%)."
    assert validate_and_ground_response(wrong_sign, "Compare", COLS, "en", hist_q4, active_session_id="live461_q4") != wrong_sign

    # 6. Zero-base comparison -> claiming 100% growth is REJECTED
    zero_obs = {
        "status": "success",
        "period_a": {"label": "2025-12-01 to 2025-12-31", "net_revenue": 0.0, "net_units": 0.0, "orders_count": 0},
        "period_b": {"label": "2026-01-01 to 2026-01-31", "net_revenue": 1355.0, "net_units": 39.0, "orders_count": 8},
        "variance": {
            "revenue_delta": 1355.0,
            "revenue_growth_percentage": None,
            "revenue_growth_status": "UNDEFINED_PREVIOUS_PERIOD_ZERO",
        },
    }
    zero_hist = [{"tool": "compare_periods", "status": "success", "observation": zero_obs}]
    bad_zero = "From December 2025 to January 2026, revenue grew 100%."
    assert validate_and_ground_response(bad_zero, "Compare Dec and Jan", COLS, "en", zero_hist) != bad_zero


def test_windows_sqlite_tempdir_cleanup() -> None:
    """Verify closing SQLiteMemoryManager before TemporaryDirectory exit avoids PermissionError on Windows."""
    with tempfile.TemporaryDirectory() as td:
        db_p = Path(td) / "cleanup_test.db"
        mm = SQLiteMemoryManager(db_path=db_p)
        try:
            mm.record_task_memory("u1", "s1", "t1", "q", "fp1", "sum", "SUCCESS", True)
        finally:
            mm.close()
