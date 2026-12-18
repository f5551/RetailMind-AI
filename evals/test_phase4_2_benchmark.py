"""Phase 4.2 — Tool & Analytical Calculation Improvements Benchmark & Regression Suite.

Runs completely locally with ZERO Gemini API calls.
Tests:
1. Temporal filtering (start_date, end_date) in rank_products & segment_sales, plus unified date validation.
2. Explicit returns metrics in summarize_sales without row/order confusion or double-deduction.
3. Segment profitability (gross_profit, gross_margin_percentage) & unified gross_profit naming,
   including complete/partial missing cost handling and financial guard compatibility.
4. MCP schema & stdio execution verification.
5. Independent reference calculation parity & live sample distribution (6 AR + 6 EN).

Preserves evals/baseline_local_results.json untouched and writes Phase 4.2 results
to evals/phase4_2_local_results.json.
"""

from __future__ import annotations

import csv
import json
import sys
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any, Dict, List

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest

from src.retailmind.data.grounding import validate_and_ground_response
from src.retailmind.data.loader import DatasetManager
from src.retailmind.mcp.client import RetailMindMCPClient
from src.retailmind.tools.implementations import (
    compare_periods,
    rank_products,
    segment_sales,
    summarize_sales,
    validate_dataset,
)
from src.retailmind.tools.registry import dispatch_tool_call, get_gemini_tool_declarations
from src.retailmind.tools.schemas import (
    ComparePeriodsInput,
    RankProductsInput,
    SegmentSalesInput,
    SummarizeSalesInput,
    ValidateDatasetInput,
)

EVALS_DIR = Path(__file__).resolve().parent
BENCHMARK_PATH = EVALS_DIR / "benchmark_40.json"
BASELINE_4_1_PATH = EVALS_DIR / "baseline_local_results.json"
PHASE4_2_OUT_PATH = EVALS_DIR / "phase4_2_local_results.json"


def _independent_csv_metrics(csv_path: Path, start_date: str | None = None, end_date: str | None = None) -> Dict[str, Any]:
    """Computes reference metrics using pure Python csv module, independent of pandas/tools."""
    with open(csv_path, encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    if start_date:
        rows = [r for r in rows if r["date"] >= start_date]
    if end_date:
        rows = [r for r in rows if r["date"] <= end_date]

    orders = len({r["order_id"] for r in rows if r.get("order_id")})
    units = round(sum(float(r["quantity"]) for r in rows), 2)
    rev = round(sum(float(r["quantity"]) * float(r["unit_price"]) for r in rows), 2)
    has_cost = all(r.get("unit_cost", "").strip() != "" for r in rows) if rows else False
    prof = (
        round(sum(float(r["quantity"]) * (float(r["unit_price"]) - float(r["unit_cost"])) for r in rows), 2)
        if has_cost
        else None
    )
    margin = round((prof / rev * 100.0), 2) if (prof is not None and rev != 0) else None
    return {
        "orders": orders,
        "units": units,
        "revenue": rev,
        "gross_profit": prof,
        "gross_margin_percentage": margin,
    }


@pytest.mark.historical_baseline
def test_benchmark_live_sample_distribution_6_ar_6_en() -> None:
    """Verify benchmark has 40 cases (20 AR, 20 EN) and live_sample is balanced 6 AR + 6 EN."""
    data = json.loads(BENCHMARK_PATH.read_text(encoding="utf-8"))
    cases = data["cases"]
    assert len(cases) == 40

    lang_counts = Counter(c["language"] for c in cases)
    assert lang_counts["ar"] == 20
    assert lang_counts["en"] == 20

    live_ar = [c for c in cases if c.get("live_sample") and c["language"] == "ar"]
    live_en = [c for c in cases if c.get("live_sample") and c["language"] == "en"]
    assert len(live_ar) == 6
    assert len(live_en) == 6
    assert data.get("live_sample_distribution") == {"ar": 6, "en": 6, "total": 12}

    # Ensure Phase 4.1 baseline file remains intact and unmodified
    assert BASELINE_4_1_PATH.exists()
    baseline_4_1 = json.loads(BASELINE_4_1_PATH.read_text(encoding="utf-8"))
    assert baseline_4_1["diagnostic_findings"]["rank_products_supports_date_filter"] is False


def test_temporal_filtering_rank_products_and_segment_sales(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify valid, empty, boundary, and invalid date filters on rank_products and segment_sales."""
    monkeypatch.setenv("RETAILMIND_DATA_DIR", str(tmp_path / "data"))
    csv_path = Path("sample_data/synthetic_sales.csv")
    DatasetManager.register_dataset("t_temp", csv_path, user_id="u1", force_test_mode=True)

    # 1. Backward compatibility (no dates)
    r_all = rank_products(RankProductsInput(session_id="t_temp", metric="revenue", top_n=3))
    assert r_all["rankings"][0]["product"] == "USB-C Hub"
    assert r_all["rankings"][0]["net_revenue"] == 640.0
    assert r_all["rankings"][0]["gross_profit"] == 384.0
    assert r_all["rankings"][0]["net_profit"] == 384.0  # Backward-compatible alias

    # 2. Valid period: February 2026 (matches TMP-EN-03 & independent calculation)
    r_feb = rank_products(
        RankProductsInput(session_id="t_temp", metric="revenue", top_n=3, start_date="2026-02-01", end_date="2026-02-28")
    )
    assert r_feb["date_filter"] == {"start_date": "2026-02-01", "end_date": "2026-02-28"}
    assert r_feb["rankings"][0]["product"] == "USB-C Hub"
    assert r_feb["rankings"][0]["net_revenue"] == 440.0
    assert r_feb["rankings"][0]["gross_profit"] == 264.0
    assert r_feb["rankings"][1]["product"] == "Gaming Headset"
    assert r_feb["rankings"][1]["net_revenue"] == 300.0

    # 3. Valid period for segment_sales: January 2026 (matches independent calculation)
    s_jan_cat = segment_sales(
        SegmentSalesInput(session_id="t_temp", dimension="category", start_date="2026-01-01", end_date="2026-01-31")
    )
    jan_ref = _independent_csv_metrics(csv_path, "2026-01-01", "2026-01-31")
    assert round(sum(s["net_revenue"] for s in s_jan_cat["segments"]), 2) == jan_ref["revenue"]
    assert round(sum(s["gross_profit"] for s in s_jan_cat["segments"]), 2) == jan_ref["gross_profit"]
    segs_by_name = {s["name"]: s for s in s_jan_cat["segments"]}
    assert segs_by_name["Electronics"]["net_revenue"] == 745.0
    assert segs_by_name["Electronics"]["gross_profit"] == 351.5
    assert segs_by_name["Electronics"]["gross_margin_percentage"] == 47.18
    assert segs_by_name["Accessories"]["net_revenue"] == 610.0
    assert segs_by_name["Accessories"]["gross_profit"] == 338.0
    assert segs_by_name["Accessories"]["gross_margin_percentage"] == 55.41

    # 4. Boundary date (exact single day 2026-02-28: ORD-1015 USB-C Hub, 7 * 20 = 140)
    r_boundary = rank_products(
        RankProductsInput(session_id="t_temp", metric="revenue", start_date="2026-02-28", end_date="2026-02-28")
    )
    assert len(r_boundary["rankings"]) == 1
    assert r_boundary["rankings"][0]["product"] == "USB-C Hub"
    assert r_boundary["rankings"][0]["net_revenue"] == 140.0

    # 5. Empty period (March 2026)
    r_empty = rank_products(
        RankProductsInput(session_id="t_temp", metric="revenue", start_date="2026-03-01", end_date="2026-03-31")
    )
    assert r_empty["status"] == "success"
    assert r_empty["rankings"] == []

    s_empty = segment_sales(
        SegmentSalesInput(session_id="t_temp", dimension="region", start_date="2026-03-01", end_date="2026-03-31")
    )
    assert s_empty["status"] == "success"
    assert s_empty["segments"] == []

    # 6. Invalid date formats and inverted ranges
    for bad_args in (
        {"session_id": "t_temp", "start_date": "2026-13-01"},
        {"session_id": "t_temp", "end_date": "not-a-date"},
        {"session_id": "t_temp", "start_date": "2026-02-15", "end_date": "2026-02-01"},
    ):
        res_r = dispatch_tool_call("rank_products", bad_args)
        assert res_r["status"] == "error"
        res_s = dispatch_tool_call("segment_sales", dict(bad_args, dimension="category"))
        assert res_s["status"] == "error"
        res_sum = dispatch_tool_call("summarize_sales", bad_args)
        assert res_sum["status"] == "error"


def test_returns_metrics_and_no_double_deduction(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify returns_metrics in summarize_sales distinguishes rows vs orders and never double-deducts."""
    monkeypatch.setenv("RETAILMIND_DATA_DIR", str(tmp_path / "data"))

    # Case A: Dataset with multi-item return order (ORD-2 has 2 return rows -> 1 affected order, 2 return rows)
    ret_csv = tmp_path / "returns_multi.csv"
    ret_csv.write_text(
        "order_id,date,product,category,quantity,unit_price,unit_cost,region\n"
        "ORD-1,2026-01-05,Mouse,Electronics,10,25.00,12.50,North\n"
        "ORD-2,2026-01-06,Mouse,Electronics,-2,25.00,12.50,North\n"
        "ORD-2,2026-01-06,Keyboard,Electronics,-1,80.00,45.00,North\n"
        "ORD-3,2026-01-07,Mouse,Electronics,-1,25.00,12.50,North\n",
        encoding="utf-8",
    )
    DatasetManager.register_dataset("t_ret", ret_csv, user_id="u1", force_test_mode=True)

    s_ret = summarize_sales(SummarizeSalesInput(session_id="t_ret"))
    # Gross sales = 10*25 = 250. Returns = (2*25) + (1*80) + (1*25) = 155. Net = 250 - 155 = 95.
    assert s_ret["net_units"] == 6.0  # 10 - 2 - 1 - 1
    assert s_ret["net_revenue"] == 95.0
    assert s_ret["total_orders"] == 3  # ORD-1, ORD-2, ORD-3

    rm = s_ret["returns_metrics"]
    assert rm["return_rows_count"] == 3
    assert rm["affected_orders_count"] == 2  # ORD-2 and ORD-3 (NOT 3 rows!)
    assert rm["affected_orders_determinable"] is True
    assert rm["affected_orders_status"] == "EXACT_DISTINCT_ORDER_IDS"
    assert rm["returned_units"] == 4.0
    assert rm["returns_value"] == 155.0
    assert rm["gross_sales_before_returns"] == 250.0
    assert rm["net_revenue_impact"] == -155.0
    assert round(rm["gross_sales_before_returns"] + rm["net_revenue_impact"], 2) == s_ret["net_revenue"]
    assert rm["return_rate_percentage_of_gross_sales"] == 62.0

    # Case B: Returns dataset WITHOUT order_id -> affected_orders_count must be None (undeterminable)
    ret_no_oid = tmp_path / "returns_no_oid.csv"
    ret_no_oid.write_text(
        "date,product,quantity,unit_price\n"
        "2026-01-05,Mouse,10,25.00\n"
        "2026-01-06,Mouse,-2,25.00\n",
        encoding="utf-8",
    )
    DatasetManager.register_dataset("t_ret_no_oid", ret_no_oid, user_id="u1", force_test_mode=True)
    s_no_oid = summarize_sales(SummarizeSalesInput(session_id="t_ret_no_oid"))
    rm2 = s_no_oid["returns_metrics"]
    assert rm2["return_rows_count"] == 1
    assert rm2["affected_orders_count"] is None
    assert rm2["affected_orders_determinable"] is False
    assert rm2["affected_orders_status"] == "UNDETERMINABLE_MISSING_ORDER_ID"
    assert rm2["returned_units"] == 2.0
    assert rm2["returns_value"] == 50.0
    assert s_no_oid["net_revenue"] == 200.0


def test_profitability_missing_partial_duplicates_and_guard(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify segment profitability with full cost, missing cost, partial cost, duplicates, and grounding."""
    monkeypatch.setenv("RETAILMIND_DATA_DIR", str(tmp_path / "data"))

    # 1. Full cost (synthetic_sales.csv)
    DatasetManager.register_dataset("t_full", "sample_data/synthetic_sales.csv", user_id="u1", force_test_mode=True)
    seg_all = segment_sales(SegmentSalesInput(session_id="t_full", dimension="category"))
    assert seg_all["has_cost_data"] is True
    assert seg_all["profit_status"] == "AVAILABLE"
    by_cat = {s["name"]: s for s in seg_all["segments"]}
    assert by_cat["Accessories"]["gross_profit"] == 854.0
    assert by_cat["Accessories"]["gross_margin_percentage"] == 56.56
    assert by_cat["Electronics"]["gross_profit"] == 671.5
    assert by_cat["Electronics"]["gross_margin_percentage"] == 46.79

    # Financial guard accepts grounded segment gross_profit & margin
    ans = (
        "Accessories generated $1,510.00 in revenue with $854.00 gross profit (56.56% margin), "
        "and Electronics generated $1,435.00 in revenue with $671.50 gross profit (46.79% margin)."
    )
    guarded = validate_and_ground_response(
        ans,
        "Break down revenue and profit by category",
        ["order_id", "date", "product", "category", "quantity", "unit_price", "unit_cost", "region"],
        "en",
        [{"tool": "segment_sales", "status": "success", "observation": seg_all}],
    )
    assert guarded == ans

    # 2. Missing cost completely (synthetic_sales_no_cost.csv)
    DatasetManager.register_dataset(
        "t_nocost", "sample_data/synthetic_sales_no_cost.csv", user_id="u1", force_test_mode=True
    )
    seg_nocost = segment_sales(SegmentSalesInput(session_id="t_nocost", dimension="category"))
    assert seg_nocost["has_cost_data"] is False
    assert seg_nocost["profit_status"] == "UNAVAILABLE"
    for s in seg_nocost["segments"]:
        assert s["gross_profit"] is None
        assert s["gross_margin_percentage"] is None

    # 3. Partial cost (one row missing unit_cost) -> must NOT expose unreliable profit/margin
    partial_csv = tmp_path / "partial_cost.csv"
    partial_csv.write_text(
        "order_id,date,product,category,quantity,unit_price,unit_cost,region\n"
        "ORD-1,2026-01-05,Mouse,Electronics,4,25.00,10.00,North\n"
        "ORD-2,2026-01-06,Hub,Accessories,2,50.00,,North\n",
        encoding="utf-8",
    )
    DatasetManager.register_dataset("t_partial", partial_csv, user_id="u1", force_test_mode=True)
    seg_partial = segment_sales(SegmentSalesInput(session_id="t_partial", dimension="category"))
    assert seg_partial["has_cost_data"] is False
    assert seg_partial["profit_status"] == "UNAVAILABLE"
    for s in seg_partial["segments"]:
        assert s["gross_profit"] is None
        assert s["gross_margin_percentage"] is None
    rank_partial = rank_products(RankProductsInput(session_id="t_partial", metric="revenue"))
    for r in rank_partial["rankings"]:
        assert r["gross_profit"] is None
        assert r["gross_margin_percentage"] is None

    # 4. Duplicate rows deduplication
    dup_csv = tmp_path / "dups.csv"
    dup_csv.write_text(
        "order_id,date,product,category,quantity,unit_price,unit_cost,region\n"
        "ORD-D1,2026-01-05,Mouse,Electronics,4,25.00,10.00,North\n"
        "ORD-D1,2026-01-05,Mouse,Electronics,4,25.00,10.00,North\n",
        encoding="utf-8",
    )
    DatasetManager.register_dataset("t_dup", dup_csv, user_id="u1", force_test_mode=True)
    v_dup = validate_dataset(ValidateDatasetInput(session_id="t_dup"))
    assert v_dup["valid_rows"] == 1
    assert v_dup["duplicate_rows_count"] == 1
    s_dup = summarize_sales(SummarizeSalesInput(session_id="t_dup"))
    assert s_dup["net_revenue"] == 100.0
    assert s_dup["profit_metrics"]["gross_profit"] == 60.0


@pytest.mark.asyncio
async def test_mcp_schemas_and_phase4_2_execution(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify MCP server exposes start_date/end_date and executes Phase 4.2 tools cleanly."""
    monkeypatch.setenv("RETAILMIND_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("RETAILMIND_CALLER_USER_ID", "mcp_u1")
    DatasetManager.register_dataset("mcp_p42", "sample_data/synthetic_sales.csv", user_id="mcp_u1", force_test_mode=True)

    # Check Gemini declarations include start_date & end_date
    decls = {d["name"]: d for d in get_gemini_tool_declarations()}
    assert "start_date" in decls["rank_products"]["parameters"]["properties"]
    assert "end_date" in decls["rank_products"]["parameters"]["properties"]
    assert "start_date" in decls["segment_sales"]["parameters"]["properties"]
    assert "end_date" in decls["segment_sales"]["parameters"]["properties"]

    client = RetailMindMCPClient(caller_user_id="mcp_u1")
    async with client:
        r_obs = await client.call_tool(
            "rank_products",
            {"session_id": "mcp_p42", "metric": "revenue", "top_n": 2, "start_date": "2026-02-01", "end_date": "2026-02-28"},
        )
        assert r_obs["status"] == "success"
        assert r_obs["rankings"][0]["product"] == "USB-C Hub"
        assert r_obs["rankings"][0]["net_revenue"] == 440.0
        assert r_obs["rankings"][0]["gross_profit"] == 264.0

        s_obs = await client.call_tool(
            "segment_sales",
            {"session_id": "mcp_p42", "dimension": "category", "start_date": "2026-01-01", "end_date": "2026-01-31"},
        )
        assert s_obs["status"] == "success"
        assert s_obs["has_cost_data"] is True
        assert s_obs["profit_status"] == "AVAILABLE"

        sum_obs = await client.call_tool("summarize_sales", {"session_id": "mcp_p42"})
        assert sum_obs["status"] == "success"
        assert sum_obs["returns_metrics"]["return_rows_count"] == 0

    # Record Phase 4.2 local results separately from Phase 4.1 baseline
    phase4_2_results = {
        "phase": "4.2",
        "benchmark_total_cases": 40,
        "live_sample_distribution": {"ar": 6, "en": 6, "total": 12},
        "live_executed": False,
        "improvements_verified": {
            "rank_products_supports_date_filter": True,
            "segment_sales_supports_date_filter": True,
            "unified_date_validation_and_filtering": True,
            "summarize_sales_returns_metrics": True,
            "segment_sales_gross_profit_and_margin": True,
            "unified_gross_profit_with_backward_compat": True,
            "partial_and_missing_cost_safe_handling": True,
            "mcp_schemas_and_stdio_verified": True,
        },
        "baseline_4_1_preserved_at": str(BASELINE_4_1_PATH),
    }
    PHASE4_2_OUT_PATH.write_text(json.dumps(phase4_2_results, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
