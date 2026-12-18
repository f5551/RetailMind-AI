"""Phase 4.3 — Context-Aware Financial Grounding Positive & Negative Test Suite.

Runs completely locally with ZERO Gemini API calls (external calls explicitly blocked).
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, Dict, List

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest

from src.retailmind.data.grounding import find_financial_contradictions, validate_and_ground_response
from src.retailmind.data.loader import DatasetManager
from src.retailmind.tools.implementations import compare_periods, rank_products, segment_sales, summarize_sales
from src.retailmind.tools.schemas import ComparePeriodsInput, RankProductsInput, SegmentSalesInput, SummarizeSalesInput

EVALS_DIR = Path(__file__).resolve().parent
PHASE4_3_OUT_PATH = EVALS_DIR / "phase4_3_local_results.json"
COLS_FULL = ["order_id", "date", "product", "category", "quantity", "unit_price", "unit_cost", "region"]
COLS_NO_COST = ["order_id", "date", "product", "category", "quantity", "unit_price", "region"]


@pytest.fixture(autouse=True)
def _block_external_gemini(monkeypatch: pytest.MonkeyPatch) -> None:
    """Ensure zero live Gemini API calls can occur during Phase 4.3 tests."""
    monkeypatch.setenv("GEMINI_API_KEY", "")


def _setup_observations(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Dict[str, Any]:
    monkeypatch.setenv("RETAILMIND_DATA_DIR", str(tmp_path / "data"))
    DatasetManager.register_dataset("s43", "sample_data/synthetic_sales.csv", user_id="u43", force_test_mode=True)
    DatasetManager.register_dataset(
        "s43_nocost", "sample_data/synthetic_sales_no_cost.csv", user_id="u43", force_test_mode=True
    )

    ret_csv = tmp_path / "returns_multi.csv"
    ret_csv.write_text(
        "order_id,date,product,category,quantity,unit_price,unit_cost,region\n"
        "ORD-1,2026-01-05,Mouse,Electronics,10,25.00,12.50,North\n"
        "ORD-2,2026-01-06,Mouse,Electronics,-2,25.00,12.50,North\n"
        "ORD-2,2026-01-06,Keyboard,Electronics,-1,80.00,45.00,North\n"
        "ORD-3,2026-01-07,Mouse,Electronics,-1,25.00,12.50,North\n",
        encoding="utf-8",
    )
    DatasetManager.register_dataset("s43_ret", ret_csv, user_id="u43", force_test_mode=True)

    return {
        "sum_all": summarize_sales(SummarizeSalesInput(session_id="s43")),
        "sum_jan": summarize_sales(SummarizeSalesInput(session_id="s43", start_date="2026-01-01", end_date="2026-01-31")),
        "sum_feb": summarize_sales(SummarizeSalesInput(session_id="s43", start_date="2026-02-01", end_date="2026-02-28")),
        "sum_empty": summarize_sales(SummarizeSalesInput(session_id="s43", start_date="2026-03-01", end_date="2026-03-31")),
        "rank_all": rank_products(RankProductsInput(session_id="s43", metric="revenue", top_n=10)),
        "rank_feb": rank_products(
            RankProductsInput(session_id="s43", metric="revenue", top_n=3, start_date="2026-02-01", end_date="2026-02-28")
        ),
        "seg_cat": segment_sales(SegmentSalesInput(session_id="s43", dimension="category")),
        "seg_jan": segment_sales(
            SegmentSalesInput(session_id="s43", dimension="category", start_date="2026-01-01", end_date="2026-01-31")
        ),
        "cmp_jf": compare_periods(
            ComparePeriodsInput(
                session_id="s43",
                period_a={"start_date": "2026-01-01", "end_date": "2026-01-31"},
                period_b={"start_date": "2026-02-01", "end_date": "2026-02-28"},
            )
        ),
        "sum_nocost": summarize_sales(SummarizeSalesInput(session_id="s43_nocost")),
        "sum_ret": summarize_sales(SummarizeSalesInput(session_id="s43_ret")),
    }


def test_positive_derived_metrics_and_recommendations_bilingual(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify valid derived metrics (AOV, growth, share, margin, returns rate) and general recommendations pass."""
    obs = _setup_observations(tmp_path, monkeypatch)
    hist = [
        {"tool": "summarize_sales", "status": "success", "observation": obs["sum_all"]},
        {"tool": "rank_products", "status": "success", "observation": obs["rank_all"]},
        {"tool": "segment_sales", "status": "success", "observation": obs["seg_cat"]},
        {"tool": "compare_periods", "status": "success", "observation": obs["cmp_jf"]},
    ]

    # 1. Derived AOV (EN & AR): 2945 / 15 = 196.33
    aov_en = "Total revenue is $2,945.00 across 15 orders (Average Order Value: $196.33)."
    assert validate_and_ground_response(aov_en, "What is AOV?", COLS_FULL, "en", hist) == aov_en

    aov_ar = "إجمالي المبيعات $2,945.00 عبر 15 طلبًا، ومتوسط قيمة الطلب $196.33."
    assert validate_and_ground_response(aov_ar, "ما متوسط قيمة الطلب؟", COLS_FULL, "ar", hist) == aov_ar

    # 2. General / conditional recommendations mentioning shipping & marketing (EN & AR)
    rec_en = "Total revenue is $2,945.00. Consider offering free shipping bundles to grow orders."
    assert validate_and_ground_response(rec_en, "Give recommendations", COLS_FULL, "en", hist) == rec_en

    rec_ar = "المبيعات $2,945.00. نوصي بدراسة تقديم عروض الشحن المجاني أو حملات التسويق لرفع الطلبات."
    assert validate_and_ground_response(rec_ar, "ما توصياتك لزيادة المبيعات؟", COLS_FULL, "ar", hist) == rec_ar

    # 3. Growth %, Share %, Segment Gross Profit & Margin %
    seg_en = (
        "Revenue grew 17.34% from January to February. USB-C Hub contributed 21.73% of revenue. "
        "Accessories generated $1,510.00 revenue and $854.00 gross profit (56.56% margin)."
    )
    assert validate_and_ground_response(seg_en, "Summarize growth and categories", COLS_FULL, "en", hist) == seg_en

    # 4. Returns metrics (Phase 4.2)
    ret_hist = [{"tool": "summarize_sales", "status": "success", "observation": obs["sum_ret"]}]
    ret_ar = "بلغت قيمة المرتجعات $155.00 بنسبة مرتجعات 62.0% من إجمالي المبيعات، وصافي الإيرادات $95.00."
    assert validate_and_ground_response(ret_ar, "لخص المرتجعات", COLS_FULL, "ar", ret_hist) == ret_ar


def test_negative_context_mismatches_and_unbacked_claims(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify fabricated numbers, wrong period/entity context, currency/unit errors, and unbacked costs are blocked."""
    obs = _setup_observations(tmp_path, monkeypatch)
    hist_periods = [
        {"tool": "summarize_sales", "status": "success", "observation": obs["sum_jan"]},
        {"tool": "summarize_sales", "status": "success", "observation": obs["sum_feb"]},
        {"tool": "rank_products", "status": "success", "observation": obs["rank_all"]},
        {"tool": "rank_products", "status": "success", "observation": obs["rank_feb"]},
    ]

    # 1. Period mismatch: Jan profit ($689.50) attributed to February 2026 (EN & AR)
    bad_period_en = "In February 2026, gross profit was $689.50."
    res_p_en = validate_and_ground_response(bad_period_en, "February profit?", COLS_FULL, "en", hist_periods)
    assert res_p_en != bad_period_en
    assert "blocked" in res_p_en.lower()

    bad_period_ar = "في شهر فبراير 2026 بلغ إجمالي الربح $689.50."
    res_p_ar = validate_and_ground_response(bad_period_ar, "ربح فبراير؟", COLS_FULL, "ar", hist_periods)
    assert res_p_ar != bad_period_ar
    assert "تم حجب" in res_p_ar

    # Correct February 2026 profit ($836.00) passes cleanly!
    good_period_en = "In February 2026, gross profit was $836.00."
    assert validate_and_ground_response(good_period_en, "February profit?", COLS_FULL, "en", hist_periods) == good_period_en

    # 2. Entity mismatch: USB-C Hub revenue ($640.00) attributed to Laptop Stand
    bad_ent_en = "Laptop Stand generated $640.00 in revenue."
    res_e_en = validate_and_ground_response(bad_ent_en, "Laptop Stand revenue?", COLS_FULL, "en", hist_periods)
    assert res_e_en != bad_ent_en
    assert "blocked" in res_e_en.lower()

    # Correct Laptop Stand revenue ($420.00) passes cleanly!
    good_ent_en = "Laptop Stand generated $420.00 in revenue."
    assert validate_and_ground_response(good_ent_en, "Laptop Stand revenue?", COLS_FULL, "en", hist_periods) == good_ent_en

    # 3. Metric-type swap on entity: USB-C Hub revenue ($640.00) claimed as gross profit
    bad_swap = "USB-C Hub gross profit was $640.00."
    assert validate_and_ground_response(bad_swap, "USB-C Hub profit?", COLS_FULL, "en", hist_periods) != bad_swap

    # 4. Unsupported currency (€2,945.00) & unit-as-currency ($87.00 when 87 is units)
    hist_all = [{"tool": "summarize_sales", "status": "success", "observation": obs["sum_all"]}]
    assert validate_and_ground_response("Total revenue is €2,945.00.", "Revenue?", COLS_FULL, "en", hist_all) != "Total revenue is €2,945.00."
    assert validate_and_ground_response("Total revenue is $87.00.", "Revenue?", COLS_FULL, "en", hist_all) != "Total revenue is $87.00."

    # 5. Unbacked cost claims (shipping/taxes/marketing) with numbers or factual deduction -> blocked
    bad_ship = "Shipping costs were $150.00."
    res_ship = validate_and_ground_response(bad_ship, "Summary?", COLS_FULL, "en", hist_all)
    assert "$150.00" not in res_ship
    assert "unavailable" in res_ship.lower()

    # Partial isolation: verified sentence kept, unbacked shipping claim stripped
    mixed = "Total revenue is $2,945.00. Shipping costs were $150.00."
    res_mixed = validate_and_ground_response(mixed, "Summary?", COLS_FULL, "en", hist_all)
    assert "$2,945.00" in res_mixed
    assert "$150.00" not in res_mixed

    # 6. Missing cost & division by zero (empty period)
    hist_nocost = [{"tool": "summarize_sales", "status": "success", "observation": obs["sum_nocost"]}]
    bad_nocost = "Net revenue is $2,945.00 and gross profit is $1,525.50."
    res_nc = validate_and_ground_response(bad_nocost, "Profit?", COLS_NO_COST, "en", hist_nocost)
    assert res_nc != bad_nocost

    hist_empty = [{"tool": "summarize_sales", "status": "success", "observation": obs["sum_empty"]}]
    bad_aov_empty = "Average Order Value in March 2026 was $196.33."
    assert validate_and_ground_response(bad_aov_empty, "March AOV?", COLS_FULL, "en", hist_empty) != bad_aov_empty

    # 7. Cross-session isolation
    foreign_hist = [
        {"tool": "summarize_sales", "status": "success", "observation": dict(obs["sum_all"], session_id="other_session")}
    ]
    cross_res = validate_and_ground_response(
        "Total revenue is $2,945.00.", "Revenue?", COLS_FULL, "en", foreign_hist, active_session_id="s43"
    )
    assert cross_res != "Total revenue is $2,945.00."

    # 8. Net Profit -> Gross Profit normalization
    norm_ar = validate_and_ground_response("صافي الربح هو $1,525.50.", "الربح؟", COLS_FULL, "ar", hist_all)
    assert "إجمالي الربح" in norm_ar
    assert "صافي الربح" not in norm_ar

    # Record structured Phase 4.3 results
    phase4_3_results = {
        "phase": "4.3",
        "live_executed": False,
        "external_gemini_blocked": True,
        "before_phase4_1_baseline": {
            "guard_blocks_derived_aov": True,
            "guard_wipes_recommendation_with_marketing_word": True,
            "context_period_entity_binding": False,
        },
        "after_phase4_3": {
            "derived_metrics_supported": ["aov", "growth_pct", "revenue_share_pct", "gross_margin_pct", "return_rate_pct"],
            "derived_aov_accepted": True,
            "general_recommendations_accepted": True,
            "unbacked_cost_claims_blocked": True,
            "partial_isolation_supported": True,
            "period_mismatch_blocked": True,
            "entity_mismatch_blocked": True,
            "currency_and_unit_mismatch_blocked": True,
            "cross_session_observation_blocked": True,
            "missing_cost_and_zero_division_safe": True,
        },
    }
    PHASE4_3_OUT_PATH.write_text(json.dumps(phase4_3_results, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
