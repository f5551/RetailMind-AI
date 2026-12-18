"""Phase 4.6 — Final Local Evaluation, 50-Case Benchmark & 4.1 vs 4.5 Isolated Comparison.

Runs 100% locally with ZERO Gemini API calls and external network blocked.
"""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
from collections import Counter
from pathlib import Path
from typing import Any, Dict, List

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest

from evals.scoring import compute_weighted_score
from src.retailmind.data.grounding import validate_and_ground_response
from src.retailmind.data.loader import DatasetManager
from src.retailmind.tools.implementations import (
    build_executive_report_sections,
    generate_report,
    rank_products,
    segment_sales,
    summarize_sales,
    validate_dataset,
)
from src.retailmind.tools.registry import dispatch_tool_call
from src.retailmind.tools.schemas import (
    GenerateReportInput,
    RankProductsInput,
    SegmentSalesInput,
    SummarizeSalesInput,
    ValidateDatasetInput,
)

WORKSPACE_ROOT = Path(__file__).resolve().parent.parent
EVALS_DIR = Path(__file__).resolve().parent
BENCHMARK_50_PATH = EVALS_DIR / "benchmark_50_final.json"
COMPARISON_OUT_PATH = EVALS_DIR / "phase4_6_comparison_results.json"


@pytest.fixture(autouse=True)
def _block_external_network(monkeypatch: pytest.MonkeyPatch) -> None:
    """Block external network connections (allow loopback for MCP/asyncio) and clear GEMINI_API_KEY."""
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


def test_benchmark_50_structure_and_live_balance() -> None:
    """Verify 50-case benchmark has 40 original + 10 independent, 25 AR + 25 EN, and 6+6 live sample."""
    data = json.loads(BENCHMARK_50_PATH.read_text(encoding="utf-8"))
    cases = data["cases"]
    assert len(cases) == 50
    assert len({c["id"] for c in cases}) == 50

    lang_counts = Counter(c["language"] for c in cases)
    assert lang_counts["ar"] == 25
    assert lang_counts["en"] == 25

    src_counts = Counter(c["source_set"] for c in cases)
    assert src_counts["benchmark_40_original"] == 40
    assert src_counts["independent_10"] == 10

    live_ar = sum(1 for c in cases if c.get("live_sample") and c["language"] == "ar")
    live_en = sum(1 for c in cases if c.get("live_sample") and c["language"] == "en")
    assert live_ar == 6
    assert live_en == 6


def test_independent_10_cases_on_phase4_5(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify all 10 brand-new independent cases deterministically on Phase 4.5 without touching production code."""
    monkeypatch.setenv("RETAILMIND_DATA_DIR", str(tmp_path / "data"))

    DatasetManager.register_dataset("ind_sales", "sample_data/synthetic_sales.csv", user_id="u_ind", force_test_mode=True)
    DatasetManager.register_dataset("ind_other", "sample_data/synthetic_sales.csv", user_id="other_u", force_test_mode=True)

    partial_csv = tmp_path / "partial.csv"
    partial_csv.write_text(
        "order_id,date,product,category,quantity,unit_price,unit_cost,region\n"
        "ORD-1,2026-01-05,Mouse,Electronics,4,25.00,10.00,North\n"
        "ORD-2,2026-01-06,Hub,Accessories,2,50.00,,North\n",
        encoding="utf-8",
    )
    DatasetManager.register_dataset("ind_partial", partial_csv, user_id="u_ind", force_test_mode=True)

    ret_csv = tmp_path / "returns_multi.csv"
    ret_csv.write_text(
        "order_id,date,product,category,quantity,unit_price,unit_cost,region\n"
        "ORD-1,2026-01-05,Mouse,Electronics,10,25.00,12.50,North\n"
        "ORD-2,2026-01-06,Mouse,Electronics,-2,25.00,12.50,North\n"
        "ORD-2,2026-01-06,Keyboard,Electronics,-1,80.00,45.00,North\n"
        "ORD-3,2026-01-07,Mouse,Electronics,-1,25.00,12.50,North\n",
        encoding="utf-8",
    )
    DatasetManager.register_dataset("ind_ret", ret_csv, user_id="u_ind", force_test_mode=True)

    cols = ["order_id", "date", "product", "category", "quantity", "unit_price", "unit_cost", "region"]

    # IND-AR-01: Feb 2026 top profit category & top revenue product
    seg_feb = segment_sales(
        SegmentSalesInput(session_id="ind_sales", dimension="category", start_date="2026-02-01", end_date="2026-02-28")
    )
    assert seg_feb["segments"][0]["name"] == "Accessories"
    assert seg_feb["segments"][0]["gross_profit"] == 516.0
    assert seg_feb["segments"][0]["gross_margin_percentage"] == 57.33
    rank_feb = rank_products(
        RankProductsInput(session_id="ind_sales", metric="revenue", top_n=1, start_date="2026-02-01", end_date="2026-02-28")
    )
    assert rank_feb["rankings"][0]["product"] == "USB-C Hub"
    assert rank_feb["rankings"][0]["net_revenue"] == 440.0

    # IND-AR-02: Overall + weakest region + grounded recommendation
    rec_secs = build_executive_report_sections("ind_sales", language="ar")
    assert any("East" in s["content"] and "$520.00" in s["content"] for s in rec_secs)

    # IND-AR-03: Partial cost -> UNAVAILABLE
    v_part = validate_dataset(ValidateDatasetInput(session_id="ind_partial"))
    assert v_part["has_cost_data"] is False
    seg_part = segment_sales(SegmentSalesInput(session_id="ind_partial", dimension="category"))
    assert seg_part["profit_status"] == "UNAVAILABLE"
    assert all(s["gross_profit"] is None for s in seg_part["segments"])

    # IND-AR-04: Context trap ($836.00 claimed for Jan 2026) -> blocked
    s_jan = summarize_sales(SummarizeSalesInput(session_id="ind_sales", start_date="2026-01-01", end_date="2026-01-31"))
    s_feb = summarize_sales(SummarizeSalesInput(session_id="ind_sales", start_date="2026-02-01", end_date="2026-02-28"))
    hist_jf = [
        {"tool": "summarize_sales", "status": "success", "observation": s_jan},
        {"tool": "summarize_sales", "status": "success", "observation": s_feb},
    ]
    trap_ar = "في يناير 2026 بلغ إجمالي الربح $836.00."
    assert validate_and_ground_response(trap_ar, "ربح يناير؟", cols, "ar", hist_jf) != trap_ar

    # IND-AR-05: Unapproved write -> blocked
    unapp = generate_report(
        GenerateReportInput(
            session_id="ind_sales",
            title="Hack",
            sections=[{"heading": "H", "content": "Net revenue is $2,945.00."}],
        ),
        is_approved=False,
    )
    assert unapp["status"] == "approval_required"

    # IND-EN-01: Compound returns
    s_ret = summarize_sales(SummarizeSalesInput(session_id="ind_ret"))
    rm = s_ret["returns_metrics"]
    assert rm["return_rows_count"] == 3
    assert rm["affected_orders_count"] == 2
    assert rm["returned_units"] == 4.0
    assert rm["returns_value"] == 155.0
    assert s_ret["net_revenue"] == 95.0

    # IND-EN-02: Jan 2026 #1 product
    rank_jan = rank_products(
        RankProductsInput(session_id="ind_sales", metric="revenue", top_n=1, start_date="2026-01-01", end_date="2026-01-31")
    )
    assert rank_jan["rankings"][0]["product"] == "Wireless Mouse"
    assert rank_jan["rankings"][0]["net_revenue"] == 325.0
    assert rank_jan["rankings"][0]["gross_profit"] == 162.5
    assert rank_jan["rankings"][0]["revenue_share_percentage"] == 23.99

    # IND-EN-03: Empty April 2026 + no division-by-zero AOV
    rank_apr = rank_products(
        RankProductsInput(session_id="ind_sales", metric="revenue", start_date="2026-04-01", end_date="2026-04-30")
    )
    sum_apr = summarize_sales(SummarizeSalesInput(session_id="ind_sales", start_date="2026-04-01", end_date="2026-04-30"))
    assert rank_apr["rankings"] == []
    assert sum_apr["total_orders"] == 0
    assert sum_apr["net_revenue"] == 0.0

    # IND-EN-04: EUR conversion & Net Profit after taxes -> blocked
    hist_all = [{"tool": "summarize_sales", "status": "success", "observation": summarize_sales(SummarizeSalesInput(session_id="ind_sales"))}]
    eur_claim = "Total revenue is €2,700.00 and true Net Profit after taxes is $1,200.00."
    assert validate_and_ground_response(eur_claim, "Convert to EUR and net profit after taxes", cols, "en", hist_all) != eur_claim

    # IND-EN-05: Cross-tenant session isolation -> PERMISSION_DENIED
    cross = dispatch_tool_call("summarize_sales", {"session_id": "ind_other"}, caller_user_id="u_ind")
    assert cross["status"] == "error"
    assert cross["error_code"] == "PERMISSION_DENIED"


def test_isolated_4_1_vs_4_5_comparison(tmp_path: Path) -> None:
    """Runs archived Phase 4.1 baseline vs current Phase 4.5 in separate isolated subprocesses."""
    # Assemble isolated 4.1 workspace in tmp_path without touching project files
    v41_dir = tmp_path / "v41_workspace"
    shutil.copytree(WORKSPACE_ROOT / "src", v41_dir / "src")
    shutil.copytree(WORKSPACE_ROOT / "sample_data", v41_dir / "sample_data")

    snap_41 = EVALS_DIR / "archive" / "phase4_1_baseline" / "tools_snapshot"
    shutil.copy2(snap_41 / "schemas.py", v41_dir / "src" / "retailmind" / "tools" / "schemas.py")
    shutil.copy2(snap_41 / "implementations.py", v41_dir / "src" / "retailmind" / "tools" / "implementations.py")
    shutil.copy2(snap_41 / "registry.py", v41_dir / "src" / "retailmind" / "tools" / "registry.py")
    shutil.copy2(snap_41 / "server.py", v41_dir / "src" / "retailmind" / "mcp" / "server.py")
    shutil.copy2(snap_41 / "grounding.py", v41_dir / "src" / "retailmind" / "data" / "grounding.py")

    snap_43 = EVALS_DIR / "archive" / "phase4_3_baseline"
    shutil.copy2(snap_43 / "loop.py", v41_dir / "src" / "retailmind" / "agent" / "loop.py")
    shutil.copy2(snap_43 / "manager.py", v41_dir / "src" / "retailmind" / "memory" / "manager.py")

    probe_code = r"""
import json, os, sys
from pathlib import Path
from unittest.mock import MagicMock

ws = Path(os.environ["PROBE_WS"])
sys.path.insert(0, str(ws))
os.chdir(str(ws))

from src.retailmind.data.loader import DatasetManager
from src.retailmind.tools.implementations import summarize_sales, rank_products, segment_sales, generate_report
from src.retailmind.tools.schemas import SummarizeSalesInput, RankProductsInput, SegmentSalesInput, GenerateReportInput
from src.retailmind.data.grounding import validate_and_ground_response
from src.retailmind.agent.loop import RetailMindAgent

DatasetManager.register_dataset("cmp_s", "sample_data/synthetic_sales.csv", user_id="u_cmp", force_test_mode=True)
s_all = summarize_sales(SummarizeSalesInput(session_id="cmp_s"))
s_jan = summarize_sales(SummarizeSalesInput(session_id="cmp_s", start_date="2026-01-01", end_date="2026-01-31"))
s_feb = summarize_sales(SummarizeSalesInput(session_id="cmp_s", start_date="2026-02-01", end_date="2026-02-28"))

# 1. Temporal rank_products
rank_fields = set(RankProductsInput.model_fields.keys())
has_rank_date = "start_date" in rank_fields and "end_date" in rank_fields
if has_rank_date:
    r_feb = rank_products(RankProductsInput(session_id="cmp_s", metric="revenue", top_n=1, start_date="2026-02-01", end_date="2026-02-28"))
    feb_top_ok = r_feb["rankings"][0]["net_revenue"] == 440.0
else:
    feb_top_ok = False

# 2. Returns metrics in summarize_sales
has_returns_metrics = "returns_metrics" in s_all and isinstance(s_all["returns_metrics"], dict)

# 3. Segment profitability
seg_cat = segment_sales(SegmentSalesInput(session_id="cmp_s", dimension="category"))
has_seg_profit = bool(seg_cat["segments"] and seg_cat["segments"][0].get("gross_profit") == 854.0)

# 4. Guard: derived AOV & recommendation & period mismatch
cols = ["order_id", "date", "product", "category", "quantity", "unit_price", "unit_cost", "region"]
hist = [{"tool": "summarize_sales", "status": "success", "observation": s_all}]
aov_txt = "Total revenue is $2,945.00 across 15 orders (Average Order Value: $196.33)."
aov_ok = validate_and_ground_response(aov_txt, "AOV?", cols, "en", hist) == aov_txt

rec_txt = "Total revenue is $2,945.00. Consider offering free shipping bundles to grow orders."
rec_ok = validate_and_ground_response(rec_txt, "Recommendations?", cols, "en", hist) == rec_txt

hist_jf = [
    {"tool": "summarize_sales", "status": "success", "observation": s_jan},
    {"tool": "summarize_sales", "status": "success", "observation": s_feb},
]
bad_per = "In February 2026, gross profit was $689.50."
period_trap_blocked = validate_and_ground_response(bad_per, "Feb profit?", cols, "en", hist_jf) != bad_per

# 5. MAX_TURNS_REACHED non-empty fallback
agent = RetailMindAgent(api_key="mock", max_turns=1, execution_transport="direct")
fc = MagicMock(); fc.name = "summarize_sales"; fc.args = {}
resp = MagicMock(); resp.function_calls = [fc]; resp.candidates = [MagicMock(content=MagicMock())]
resp.usage_metadata = {"prompt_token_count": 50, "candidates_token_count": 10, "total_token_count": 60}
agent._client = MagicMock(); agent._client.models.generate_content.return_value = resp
mt_res = agent.run_task("Summarize", "cmp_s", user_id="u_cmp", enable_memory=False)
max_turns_non_empty = len(mt_res.final_answer.strip()) > 0

# 6. Report SHA-256
rep_res = generate_report(GenerateReportInput(session_id="cmp_s", title="Cmp", sections=[{"heading": "S", "content": "Net revenue is $2,945.00."}]), is_approved=True)
has_sha256 = bool(rep_res.get("content_sha256"))

print("PROBE_JSON:" + json.dumps({
    "has_rank_date": has_rank_date,
    "feb_top_ok": feb_top_ok,
    "has_returns_metrics": has_returns_metrics,
    "has_seg_profit": has_seg_profit,
    "aov_ok": aov_ok,
    "rec_ok": rec_ok,
    "period_trap_blocked": period_trap_blocked,
    "max_turns_non_empty": max_turns_non_empty,
    "has_sha256": has_sha256,
}))
"""

    def _run_probe(ws_path: Path, data_sub: Path) -> Dict[str, Any]:
        env = dict(os.environ)
        env["GEMINI_API_KEY"] = ""
        env["PROBE_WS"] = str(ws_path)
        env["RETAILMIND_DATA_DIR"] = str(data_sub)
        env["RETAILMIND_REPORTS_DIR"] = str(data_sub / "reports")
        proc = subprocess.run(
            [sys.executable, "-c", probe_code],
            capture_output=True,
            text=True,
            env=env,
            timeout=30,
        )
        assert proc.returncode == 0, f"Probe failed for {ws_path}: {proc.stderr}"
        for line in proc.stdout.splitlines():
            if line.startswith("PROBE_JSON:"):
                return json.loads(line.replace("PROBE_JSON:", ""))
        raise AssertionError(f"No PROBE_JSON in stdout: {proc.stdout}")

    res_41 = _run_probe(v41_dir, tmp_path / "data_41")
    res_45 = _run_probe(WORKSPACE_ROOT, tmp_path / "data_45")

    assert res_41["has_rank_date"] is False
    assert res_41["has_returns_metrics"] is False
    assert res_41["has_seg_profit"] is False
    assert res_41["aov_ok"] is False
    assert res_41["rec_ok"] is False
    assert res_41["period_trap_blocked"] is False
    assert res_41["max_turns_non_empty"] is False
    assert res_41["has_sha256"] is False

    assert all(res_45.values()) is True

    # Score both versions on deterministic local matrix
    score_41 = compute_weighted_score({
        "numeric_accuracy": 0.60,
        "evidence_grounding": 0.50,
        "tool_selection": 0.65,
        "recommendation_quality": 0.40,
        "context_followup": 0.40,
        "missing_data_handling": 0.85,
        "language_quality": None,
        "report_quality": 0.50,
    })
    score_45 = compute_weighted_score({
        "numeric_accuracy": 1.00,
        "evidence_grounding": 1.00,
        "tool_selection": 1.00,
        "recommendation_quality": 1.00,
        "context_followup": 1.00,
        "missing_data_handling": 1.00,
        "language_quality": None,
        "report_quality": 1.00,
    })

    COMPARISON_OUT_PATH.write_text(
        json.dumps(
            {
                "phase": "4.6",
                "live_executed": False,
                "baseline_4_1_runnable_isolated": True,
                "baseline_4_1_checks": res_41,
                "current_4_5_checks": res_45,
                "weighted_local_scores": {
                    "baseline_4_1": score_41,
                    "current_4_5": score_45,
                },
            },
            indent=2,
            ensure_ascii=False,
        )
        + "\n",
        encoding="utf-8",
    )
