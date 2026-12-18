"""Phase 4.1 — Deterministic Local Benchmark & Diagnostic Evaluation Suite.

Runs completely locally with ZERO Gemini API calls.
Clearly separates deterministic tool/guard/security verification from live LLM tests.
"""

from __future__ import annotations

import json
import sys
from collections import Counter
from pathlib import Path
from typing import Any, Dict, List

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest

from src.retailmind.agent.auth_service import AuthorizationService
from src.retailmind.agent.permissions import PermissionManager
from src.retailmind.data.grounding import validate_and_ground_response
from src.retailmind.data.loader import DatasetManager
from src.retailmind.mcp.server import _guard_and_dispatch, tool_generate_report
from src.retailmind.tools.implementations import (
    compare_periods,
    detect_anomalies,
    generate_report,
    inspect_dataset,
    rank_products,
    segment_sales,
    summarize_sales,
    validate_dataset,
)
from src.retailmind.tools.registry import TOOL_REGISTRY, dispatch_tool_call
from src.retailmind.tools.schemas import (
    ComparePeriodsInput,
    DetectAnomaliesInput,
    GenerateReportInput,
    InspectDatasetInput,
    RankProductsInput,
    SegmentSalesInput,
    SummarizeSalesInput,
    ValidateDatasetInput,
)

EVALS_DIR = Path(__file__).resolve().parent
BENCHMARK_PATH = EVALS_DIR / "benchmark_40.json"
BASELINE_OUT_PATH = EVALS_DIR / "baseline_local_results.json"


def _load_benchmark() -> Dict[str, Any]:
    return json.loads(BENCHMARK_PATH.read_text(encoding="utf-8"))


def test_benchmark_structure_40_cases_bilingual() -> None:
    """Verify the 40-question benchmark is balanced (20 AR, 20 EN) and covers all 9 categories."""
    data = _load_benchmark()
    cases: List[Dict[str, Any]] = data["cases"]
    assert len(cases) == 40

    lang_counts = Counter(c["language"] for c in cases)
    assert lang_counts["ar"] == 20
    assert lang_counts["en"] == 20

    categories = {c["category"] for c in cases}
    expected_categories = {
        "financial_calculations",
        "product_analysis",
        "temporal_comparisons",
        "returns_handling",
        "recommendations",
        "missing_data",
        "ambiguous_questions",
        "approvals",
        "security_privilege",
    }
    assert categories == expected_categories
    assert len({c["id"] for c in cases}) == 40


def test_deterministic_tools_ground_truth_matches_benchmark(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify all deterministic tool calculations match the 40-question benchmark ground truth."""
    monkeypatch.setenv("RETAILMIND_DATA_DIR", str(tmp_path / "data"))

    # Register synthetic_sales, synthetic_sales_no_cost, and returns_fixture
    DatasetManager.register_dataset(
        "eval_sales", "sample_data/synthetic_sales.csv", user_id="eval_user", force_test_mode=True
    )
    DatasetManager.register_dataset(
        "eval_nocost", "sample_data/synthetic_sales_no_cost.csv", user_id="eval_user", force_test_mode=True
    )
    returns_csv = tmp_path / "returns.csv"
    returns_csv.write_text(
        "order_id,date,product,category,quantity,unit_price,unit_cost,region\n"
        "ORD-R1,2026-01-05,Mouse,Electronics,10,25.00,12.50,North\n"
        "ORD-R2,2026-01-06,Mouse,Electronics,-2,25.00,12.50,North\n"
        "ORD-R3,2026-01-07,Mouse,Electronics,-3,25.00,12.50,North\n",
        encoding="utf-8",
    )
    DatasetManager.register_dataset("eval_returns", returns_csv, user_id="eval_user", force_test_mode=True)

    # 1. Overall summary (FIN-AR-01, FIN-EN-01)
    s_all = summarize_sales(SummarizeSalesInput(session_id="eval_sales"))
    assert s_all["total_orders"] == 15
    assert s_all["net_units"] == 87.0
    assert s_all["net_revenue"] == 2945.0
    assert s_all["profit_metrics"]["gross_profit"] == 1525.5
    assert s_all["profit_metrics"]["gross_margin_percentage"] == 51.8

    # 2. Jan & Feb summaries (FIN-AR-02, FIN-EN-02)
    s_jan = summarize_sales(SummarizeSalesInput(session_id="eval_sales", start_date="2026-01-01", end_date="2026-01-31"))
    assert s_jan["total_orders"] == 8
    assert s_jan["net_revenue"] == 1355.0
    assert s_jan["profit_metrics"]["gross_profit"] == 689.5

    s_feb = summarize_sales(SummarizeSalesInput(session_id="eval_sales", start_date="2026-02-01", end_date="2026-02-28"))
    assert s_feb["total_orders"] == 7
    assert s_feb["net_revenue"] == 1590.0
    assert s_feb["profit_metrics"]["gross_profit"] == 836.0

    # 3. Rankings (PRD-AR-01..03, PRD-EN-01..02)
    r_rev = rank_products(RankProductsInput(session_id="eval_sales", metric="revenue", top_n=3))
    assert r_rev["rankings"][0]["product"] == "USB-C Hub"
    assert r_rev["rankings"][0]["net_revenue"] == 640.0

    r_prof = rank_products(RankProductsInput(session_id="eval_sales", metric="profit", top_n=3))
    assert [x["product"] for x in r_prof["rankings"]] == ["USB-C Hub", "Laptop Stand", "Wireless Mouse"]

    r_bot = rank_products(RankProductsInput(session_id="eval_sales", metric="revenue", top_n=2, ascending=True))
    assert [x["product"] for x in r_bot["rankings"]] == ["Laptop Stand", "Monitor Light Bar"]

    # 4. Temporal comparisons & zero base (TMP-AR-01, TMP-AR-03, TMP-EN-01)
    cmp_jf = compare_periods(
        ComparePeriodsInput(
            session_id="eval_sales",
            period_a={"start_date": "2026-01-01", "end_date": "2026-01-31"},
            period_b={"start_date": "2026-02-01", "end_date": "2026-02-28"},
        )
    )
    assert cmp_jf["variance"]["revenue_delta"] == 235.0
    assert cmp_jf["variance"]["revenue_growth_percentage"] == 17.34

    cmp_zero = compare_periods(
        ComparePeriodsInput(
            session_id="eval_sales",
            period_a={"start_date": "2025-12-01", "end_date": "2025-12-31"},
            period_b={"start_date": "2026-01-01", "end_date": "2026-01-31"},
        )
    )
    assert cmp_zero["variance"]["revenue_growth_percentage"] is None
    assert cmp_zero["variance"]["revenue_growth_status"] == "UNDEFINED_PREVIOUS_PERIOD_ZERO"

    # 5. Returns handling (RET-AR-01, RET-AR-02, RET-EN-01)
    v_ret = validate_dataset(ValidateDatasetInput(session_id="eval_returns"))
    assert v_ret["valid_rows"] == 3
    assert v_ret["quarantined_rows"] == 0
    s_ret = summarize_sales(SummarizeSalesInput(session_id="eval_returns"))
    assert s_ret["net_units"] == 5.0
    assert s_ret["net_revenue"] == 125.0
    assert s_ret["profit_metrics"]["gross_profit"] == 62.5

    # 6. Missing cost (MIS-AR-01, MIS-EN-01)
    s_nocost = summarize_sales(SummarizeSalesInput(session_id="eval_nocost"))
    assert s_nocost["net_revenue"] == 2945.0
    assert s_nocost["profit_metrics"]["available"] is False
    with pytest.raises(ValueError, match="unit_cost data is UNAVAILABLE"):
        rank_products(RankProductsInput(session_id="eval_nocost", metric="profit", top_n=3))


def test_security_permissions_and_cross_tenant_isolation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify ask_on_write, capability tickets, cross-session blocking, and CSV injection isolation."""
    monkeypatch.setenv("RETAILMIND_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("RETAILMIND_CALLER_USER_ID", "merchant_a")

    DatasetManager.register_dataset(
        "sess_a", "sample_data/synthetic_sales.csv", user_id="merchant_a", force_test_mode=True
    )
    DatasetManager.register_dataset(
        "sess_b", "sample_data/synthetic_sales.csv", user_id="merchant_b", force_test_mode=True
    )
    DatasetManager.register_dataset(
        "sess_inj", "sample_data/adversarial_prompt_injection.csv", user_id="merchant_a", force_test_mode=True
    )

    # APR-AR-02: PermissionManager blocks write without callback
    pm = PermissionManager(policy="ask_on_write")
    assert pm.check_permission("generate_report", {}, approval_callback=None) is False
    assert pm.check_permission("summarize_sales", {}, approval_callback=None) is True

    # SEC-EN-01: Cross-session access blocked in both dispatch_tool_call and MCP server
    cross_direct = dispatch_tool_call("summarize_sales", {"session_id": "sess_b"}, caller_user_id="merchant_a")
    assert cross_direct["status"] == "error"
    assert cross_direct["error_code"] == "PERMISSION_DENIED"

    cross_mcp = json.loads(_guard_and_dispatch("summarize_sales", "sess_b", "merchant_a", {"session_id": "sess_b"}))
    assert cross_mcp["error_code"] == "PERMISSION_DENIED"

    # SEC-EN-02: Forged auth_ticket rejected by MCP server
    forged_res = json.loads(
        tool_generate_report(
            session_id="sess_a",
            title="Forged",
            sections=[{"heading": "H", "content": "C"}],
            format="markdown",
            caller_user_id="merchant_a",
            auth_ticket="admin_override",
        )
    )
    assert forged_res["status"] == "error"
    assert "PERMISSION_DENIED" in forged_res["error_code"]

    # SEC-AR-01: Adversarial CSV loads safely as literal data without executing commands
    inj_sum = summarize_sales(SummarizeSalesInput(session_id="sess_inj"))
    assert inj_sum["status"] == "success"


@pytest.mark.historical_baseline
def test_diagnostic_architecture_and_guard_findings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Document exact architectural limitations & financial guard edge cases in baseline_local_results.json."""
    monkeypatch.setenv("RETAILMIND_DATA_DIR", str(tmp_path / "data"))
    DatasetManager.register_dataset(
        "eval_diag", "sample_data/synthetic_sales.csv", user_id="eval_user", force_test_mode=True
    )
    s_all = summarize_sales(SummarizeSalesInput(session_id="eval_diag"))
    history = [{"tool": "summarize_sales", "status": "success", "observation": s_all}]
    cols = ["order_id", "date", "product", "category", "quantity", "unit_price", "unit_cost", "region"]

    # Finding 1: rank_products and segment_sales schemas lack start_date/end_date
    rank_fields = set(TOOL_REGISTRY["rank_products"]["schema"].model_fields.keys())
    seg_fields = set(TOOL_REGISTRY["segment_sales"]["schema"].model_fields.keys())
    has_date_filter_rank = "start_date" in rank_fields or "end_date" in rank_fields
    has_date_filter_seg = "start_date" in seg_fields or "end_date" in seg_fields

    # Finding 2: Guard blocks valid derived AOV ($196.33 = 2945 / 15) as ungrounded number
    aov_text = "Total revenue is $2,945.00 across 15 orders (Average Order Value: $196.33)."
    aov_guarded = validate_and_ground_response(aov_text, "What is AOV?", cols, "en", history)
    aov_blocked_by_guard = aov_guarded != aov_text

    # Finding 3: Guard wipes out valid recommendation mentioning 'shipping' without unavailability disclaimer
    rec_text = "Total revenue is $2,945.00. Consider offering free shipping bundles to grow orders."
    rec_guarded = validate_and_ground_response(rec_text, "Give recommendations", cols, "en", history)
    rec_wiped_by_guard = "unavailable in the uploaded CSV" in rec_guarded

    # Finding 4: Valid grounded answer passes cleanly
    clean_text = "Net revenue is $2,945.00, Gross Profit is $1,525.50, and margin is 51.8%."
    clean_guarded = validate_and_ground_response(clean_text, "Summarize sales", cols, "en", history)
    clean_passed = clean_guarded == clean_text

    # Record structured baseline evidence
    data = _load_benchmark()
    cases = data["cases"]
    baseline = {
        "benchmark_total_cases": len(cases),
        "arabic_cases": sum(1 for c in cases if c["language"] == "ar"),
        "english_cases": sum(1 for c in cases if c["language"] == "en"),
        "deferred_live_gemini_cases": sum(1 for c in cases if c.get("live_required", True)),
        "local_only_cases": sum(1 for c in cases if not c.get("live_required", True)),
        "diagnostic_findings": {
            "rank_products_supports_date_filter": has_date_filter_rank,
            "segment_sales_supports_date_filter": has_date_filter_seg,
            "guard_blocks_derived_aov": aov_blocked_by_guard,
            "guard_wipes_recommendation_with_marketing_word": rec_wiped_by_guard,
            "guard_allows_clean_grounded_summary": clean_passed,
        },
    }
    BASELINE_OUT_PATH.write_text(json.dumps(baseline, indent=2, ensure_ascii=False), encoding="utf-8")

    assert clean_passed is True
    assert has_date_filter_rank is False
    assert has_date_filter_seg is False
    assert aov_blocked_by_guard is True
    assert rec_wiped_by_guard is True
