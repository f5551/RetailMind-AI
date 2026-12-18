"""RetailMind AI — Phase 1 Acceptance Tests: Financial Accuracy, Deduplication & Agent Reliability."""

from pathlib import Path
from unittest.mock import MagicMock
import pandas as pd
import pytest
from google.genai import types

from app import compute_period_metrics
from src.retailmind.agent.loop import RetailMindAgent, validate_and_ground_response
from src.retailmind.data.loader import DatasetManager
from src.retailmind.tools.implementations import generate_report, summarize_sales
from src.retailmind.tools.schemas import GenerateReportInput, ReportSectionItem, SummarizeSalesInput
from src.retailmind.ui.i18n import TRANSLATIONS

WORKSPACE_ROOT = Path(__file__).resolve().parent.parent


def test_acceptance_1_duplicate_order_and_returns_exact_math():
    """Acceptance Criterion 1:
    O1 (qty=2, price=100, cost=60) + exact duplicate O1 + O2 (qty=1, price=50, cost=30)
    + O3 return (qty=-1, price=100, cost=60)
    => net_revenue=150, gross_profit=60, gross_margin=40%, net_units=2.
    """
    df = pd.DataFrame(
        [
            {"order_id": "O1", "date": "2026-01-10", "product": "ItemA", "quantity": 2, "unit_price": 100.0, "unit_cost": 60.0},
            {"order_id": "O1", "date": "2026-01-10", "product": "ItemA", "quantity": 2, "unit_price": 100.0, "unit_cost": 60.0},
            {"order_id": "O2", "date": "2026-01-11", "product": "ItemB", "quantity": 1, "unit_price": 50.0, "unit_cost": 30.0},
            {"order_id": "O3", "date": "2026-01-12", "product": "ItemA", "quantity": -1, "unit_price": 100.0, "unit_cost": 60.0},
        ]
    )
    session_id = "test_acc1_dup_returns"
    DatasetManager.clear_session(session_id)
    processed = DatasetManager.register_dataset(session_id, df, user_id="tester")

    # Deduplication removed 1 exact duplicate row, keeping 3 valid rows
    assert len(processed.valid_df) == 3
    assert processed.duplicate_rows_count >= 1

    # Verify tool calculation
    res = summarize_sales(SummarizeSalesInput(session_id=session_id))
    assert res["net_revenue"] == 150.0
    assert res["net_units"] == 2.0
    assert res["total_orders"] == 3
    assert res["profit_metrics"]["available"] is True
    assert res["profit_metrics"]["gross_profit"] == 60.0
    assert res["profit_metrics"]["gross_margin_percentage"] == 40.0

    # Verify dashboard parity
    dash = compute_period_metrics(processed.valid_df, processed.has_cost_data)
    assert dash["net_revenue"] == 150.0
    assert dash["gross_profit"] == 60.0
    assert round(dash["margin_pct"], 2) == 40.0
    assert dash["total_units"] == 2
    DatasetManager.clear_session(session_id)


def test_multi_item_order_and_no_order_id_preserved():
    """Verify multi-item orders (same order_id, different items) and identical rows without order_id are NOT deleted."""
    # 1. Multi-item order with same order_id
    df_multi = pd.DataFrame(
        [
            {"order_id": "ORD-1", "date": "2026-01-10", "product": "Mouse", "quantity": 1, "unit_price": 25.0, "unit_cost": 10.0},
            {"order_id": "ORD-1", "date": "2026-01-10", "product": "Keyboard", "quantity": 1, "unit_price": 75.0, "unit_cost": 40.0},
        ]
    )
    sid1 = "test_multi_item_order"
    DatasetManager.clear_session(sid1)
    p1 = DatasetManager.register_dataset(sid1, df_multi, user_id="tester")
    assert len(p1.valid_df) == 2
    res1 = summarize_sales(SummarizeSalesInput(session_id=sid1))
    assert res1["net_revenue"] == 100.0
    assert res1["total_orders"] == 1
    DatasetManager.clear_session(sid1)

    # 2. Identical rows WITHOUT order_id (must be preserved as legitimate separate sales, only flagged)
    df_no_oid = pd.DataFrame(
        [
            {"date": "2026-01-10", "product": "Mouse", "quantity": 1, "unit_price": 25.0, "unit_cost": 10.0},
            {"date": "2026-01-10", "product": "Mouse", "quantity": 1, "unit_price": 25.0, "unit_cost": 10.0},
        ]
    )
    sid2 = "test_no_order_id_preserved"
    DatasetManager.clear_session(sid2)
    p2 = DatasetManager.register_dataset(sid2, df_no_oid, user_id="tester")
    assert len(p2.valid_df) == 2
    assert p2.duplicate_rows_count == 1
    res2 = summarize_sales(SummarizeSalesInput(session_id=sid2))
    assert res2["net_revenue"] == 50.0
    DatasetManager.clear_session(sid2)


def test_acceptance_2_programmatic_guard_blocks_fabricated_shipping_and_expenses():
    """Acceptance Criterion 2:
    When asked about shipping costs or operating expenses not in CSV columns,
    programmatic guard blocks fabricated causes/numbers and states data is unavailable.
    """
    cols = ["order_id", "date", "product", "category", "quantity", "unit_price", "unit_cost", "region"]

    # Case A: Model fabricates shipping cost explanation in Arabic
    hallucinated_ar = "انخفض هامش فئة الإلكترونيات 8% بسبب ارتفاع تكلفة الشحن."
    grounded_ar = validate_and_ground_response(
        final_answer=hallucinated_ar,
        user_query="ما هي تكاليف الشحن والمصروفات؟",
        dataset_columns=cols,
        language="ar",
    )
    assert "غير متوفرة" in grounded_ar
    assert "8%" not in grounded_ar

    # Case B: Model fabricates shipping cost in English
    hallucinated_en = "Margin dropped because freight and shipping costs rose by $500."
    grounded_en = validate_and_ground_response(
        final_answer=hallucinated_en,
        user_query="Why did margin drop?",
        dataset_columns=cols,
        language="en",
    )
    assert "unavailable" in grounded_en.lower()
    assert "$500" not in grounded_en

    # Case C: Model properly states unavailability — preserved
    proper_en = "Shipping costs are not available in the uploaded dataset."
    assert validate_and_ground_response(proper_en, "What are the shipping costs?", cols, "en") == proper_en


def test_acceptance_2_agent_loop_enforces_guard_programmatically(tmp_path: Path):
    """Integration test (MockLLM, zero paid API calls): RetailMindAgent blocks hallucinated shipping claims."""
    session_id = "test_agent_guard_shipping"
    DatasetManager.clear_session(session_id)
    csv_path = WORKSPACE_ROOT / "sample_data" / "synthetic_sales.csv"
    DatasetManager.register_dataset(session_id, csv_path, user_id="tester")

    agent = RetailMindAgent(api_key="dummy_test_key", execution_transport="direct")
    mock_client = MagicMock()
    mock_part = MagicMock()
    mock_part.text = "تكاليف الشحن بلغت 320 دولاراً هذا الشهر وأثرت على الأرباح."
    mock_candidate = MagicMock()
    mock_candidate.content = types.Content(role="model", parts=[types.Part.from_text(text=mock_part.text)])
    mock_resp = MagicMock()
    mock_resp.candidates = [mock_candidate]
    mock_resp.function_calls = []
    mock_resp.text = mock_part.text
    mock_resp.usage_metadata = MagicMock(
        prompt_token_count=100,
        candidates_token_count=30,
        total_token_count=130,
        cached_content_token_count=0,
        thoughts_token_count=0,
    )
    mock_client.models.generate_content.return_value = mock_resp
    agent._client = mock_client

    result = agent.run_task(
        user_query="كم بلغت تكاليف الشحن؟",
        session_id=session_id,
        user_id="tester",
        enable_memory=False,
        language="ar",
    )
    assert "غير متوفرة" in result.final_answer
    assert "320" not in result.final_answer
    DatasetManager.clear_session(session_id)


def test_acceptance_3_consistency_and_gross_profit_terminology():
    """Acceptance Criterion 3:
    Synthetic sample metrics match independent calculation ($2,945.00 revenue,
    $1,525.50 gross profit, 51.8% margin) and UI/Agent terminology uses Gross Profit (إجمالي الربح).
    """
    session_id = "test_acc3_parity"
    DatasetManager.clear_session(session_id)
    csv_path = WORKSPACE_ROOT / "sample_data" / "synthetic_sales.csv"
    processed = DatasetManager.register_dataset(session_id, csv_path, user_id="tester")

    # Dashboard metrics
    dash = compute_period_metrics(processed.valid_df, processed.has_cost_data)
    assert dash["net_revenue"] == 2945.0
    assert dash["gross_profit"] == 1525.5
    assert round(dash["margin_pct"], 1) == 51.8

    # Tool metrics
    tool_res = summarize_sales(SummarizeSalesInput(session_id=session_id))
    assert tool_res["net_revenue"] == 2945.0
    assert tool_res["profit_metrics"]["gross_profit"] == 1525.5
    assert round(tool_res["profit_metrics"]["gross_margin_percentage"], 1) == 51.8

    # Bilingual UI terminology consistency
    assert TRANSLATIONS["ref_profit_title"]["en"] == "Gross Profit"
    assert TRANSLATIONS["ref_profit_title"]["ar"] == "إجمالي الربح"
    assert TRANSLATIONS["kpi_gross_profit"]["en"] == "Gross Profit"
    assert TRANSLATIONS["kpi_gross_profit"]["ar"] == "إجمالي الربح"

    # Programmatic terminology normalization
    cols = processed.raw_df.columns.tolist()
    assert validate_and_ground_response("Net Profit is $1,525.50", "profit?", cols, "en") == "Gross Profit is $1,525.50"
    assert validate_and_ground_response("صافي الربح هو 1,525.50 دولار", "الربح؟", cols, "ar") == "إجمالي الربح هو 1,525.50 دولار"

    # Backward-compatible net_profit key must carry explicit GROSS_PROFIT_ONLY metadata
    assert tool_res["profit_metrics"]["profit_type"] == "GROSS_PROFIT_ONLY"
    assert "Deprecated alias" in tool_res["profit_metrics"]["net_profit_note"]

    DatasetManager.clear_session(session_id)


def test_missing_cost_handling_and_report_consistency(tmp_path: Path):
    """Verify missing unit_cost marks profit UNAVAILABLE and generate_report normalizes profit terms."""
    df_no_cost = pd.DataFrame(
        [
            {"order_id": "M1", "date": "2026-01-10", "product": "Mouse", "quantity": 2, "unit_price": 25.0},
            {"order_id": "M2", "date": "2026-01-11", "product": "Hub", "quantity": 1, "unit_price": 50.0},
        ]
    )
    sid = "test_missing_cost_p1"
    DatasetManager.clear_session(sid)
    processed = DatasetManager.register_dataset(sid, df_no_cost, user_id="tester")
    assert processed.has_cost_data is False

    res = summarize_sales(SummarizeSalesInput(session_id=sid))
    assert res["net_revenue"] == 100.0
    assert res["profit_metrics"]["available"] is False
    assert res["profit_metrics"]["gross_profit"] == "UNAVAILABLE"
    assert res["profit_metrics"]["gross_margin_percentage"] == "UNAVAILABLE"

    dash = compute_period_metrics(processed.valid_df, processed.has_cost_data)
    assert dash["net_revenue"] == 100.0
    assert dash["gross_profit"] is None
    assert dash["margin_pct"] is None

    # Report consistency: Net Profit / صافي الربح normalized to Gross Profit / إجمالي الربح
    rep_res = generate_report(
        GenerateReportInput(
            session_id=sid,
            title="تقرير صافي الربح / Net Profit Report",
            format="markdown",
            sections=[
                ReportSectionItem(heading="صافي الربح", content="Net Profit is UNAVAILABLE because cost is unavailable.")
            ],
        ),
        is_approved=True,
    )
    assert rep_res["status"] == "success"
    rep_text = (WORKSPACE_ROOT / rep_res["file_path"]).read_text(encoding="utf-8")
    assert "إجمالي الربح" in rep_text
    assert "Gross Profit" in rep_text
    assert "صافي الربح" not in rep_text
    assert "Net Profit" not in rep_text
    (WORKSPACE_ROOT / rep_res["file_path"]).unlink(missing_ok=True)
    DatasetManager.clear_session(sid)


def test_programmatic_guard_blocks_fabricated_financial_numbers():
    """Verify programmatic guard blocks fabricated numbers when no tool backed them and flags mismatched numbers."""
    cols = ["order_id", "date", "product", "quantity", "unit_price", "unit_cost"]

    # 1. No tool calls executed -> fabricated currency/percentage blocked completely
    blocked_en = validate_and_ground_response(
        final_answer="Total revenue was $9,999.00 with a 75% margin.",
        user_query="What are total sales?",
        dataset_columns=cols,
        language="en",
        tool_calls_history=[],
    )
    assert "$9,999.00" not in blocked_en
    assert "75%" not in blocked_en

    # 2. Tool executed with $2,945.00 and 51.8% -> grounded answer passes cleanly
    tool_hist = [
        {
            "tool": "summarize_sales",
            "status": "success",
            "observation": {
                "net_revenue": 2945.0,
                "profit_metrics": {"available": True, "gross_profit": 1525.5, "gross_margin_percentage": 51.8},
            },
        }
    ]
    clean_ar = validate_and_ground_response(
        final_answer="بلغت المبيعات 2,945.00 دولار وإجمالي الربح $1,525.50 بهامش 51.8%.",
        user_query="ما هي المبيعات؟",
        dataset_columns=cols,
        language="ar",
        tool_calls_history=tool_hist,
    )
    assert "تنبيه التحقق المالي" not in clean_ar

    # 3. Tool executed, but model injects wrong $5,000 -> blocked & replaced (wrong claim NOT shown)
    blocked_wrong = validate_and_ground_response(
        final_answer="بلغت المبيعات $5,000.00.",
        user_query="ما هي المبيعات؟",
        dataset_columns=cols,
        language="ar",
        tool_calls_history=tool_hist,
    )
    assert "5,000" not in blocked_wrong
    assert "2,945.00" in blocked_wrong
    assert "تم حجب" in blocked_wrong

    # 4. Metric swap: Revenue=$1,525.50 and Gross Profit=$2,945.00 -> blocked & replaced
    swapped_en = validate_and_ground_response(
        final_answer="Revenue is $1,525.50 and Gross Profit is $2,945.00.",
        user_query="Summarize revenue and profit.",
        dataset_columns=cols,
        language="en",
        tool_calls_history=tool_hist,
    )
    assert "Revenue $2,945.00" in swapped_en
    assert "Gross Profit $1,525.50" in swapped_en
    assert "Revenue is $1,525.50" not in swapped_en

    swapped_ar = validate_and_ground_response(
        final_answer="المبيعات $1,525.50 وإجمالي الربح $2,945.00.",
        user_query="لخص المبيعات والربح",
        dataset_columns=cols,
        language="ar",
        tool_calls_history=tool_hist,
    )
    assert "المبيعات $2,945.00" in swapped_ar
    assert "إجمالي الربح $1,525.50" in swapped_ar
    assert "المبيعات $1,525.50" not in swapped_ar


def test_report_blocks_wrong_or_swapped_numbers_even_when_approved():
    """Acceptance Criterion 2 (Closing Phase 1):
    generate_report rejects contradictory or swapped financial numbers even with is_approved=True,
    while preserving human approval gating (is_approved=False) and allowing grounded reports.
    """
    sid = "test_report_grounding_p1"
    DatasetManager.clear_session(sid)
    csv_path = WORKSPACE_ROOT / "sample_data" / "synthetic_sales.csv"
    DatasetManager.register_dataset(sid, csv_path, user_id="tester")

    # 1. Human approval gating still enforced when is_approved=False
    unapproved = generate_report(
        GenerateReportInput(
            session_id=sid,
            title="Executive Summary",
            format="markdown",
            sections=[ReportSectionItem(heading="Sales", content="Revenue is $2,945.00.")],
        ),
        is_approved=False,
    )
    assert unapproved["status"] == "approval_required"

    # 2. Wrong number ($5,000 instead of $2,945.00) rejected even when is_approved=True
    wrong_rep = generate_report(
        GenerateReportInput(
            session_id=sid,
            title="Executive Summary",
            format="markdown",
            sections=[ReportSectionItem(heading="Sales", content="Revenue is $5,000.00.")],
        ),
        is_approved=True,
    )
    assert wrong_rep["status"] == "error"
    assert wrong_rep["error_code"] == "UNGROUNDED_FINANCIAL_CLAIM"

    # 3. Swapped numbers (Revenue=$1,525.50, Gross Profit=$2,945.00) rejected even when is_approved=True
    swapped_rep = generate_report(
        GenerateReportInput(
            session_id=sid,
            title="Executive Summary",
            format="markdown",
            sections=[
                ReportSectionItem(
                    heading="Summary",
                    content="Revenue is $1,525.50. Gross Profit is $2,945.00.",
                )
            ],
        ),
        is_approved=True,
    )
    assert swapped_rep["status"] == "error"
    assert swapped_rep["error_code"] == "UNGROUNDED_FINANCIAL_CLAIM"

    # 4. Grounded accurate report succeeds when is_approved=True
    valid_rep = generate_report(
        GenerateReportInput(
            session_id=sid,
            title="Executive Summary",
            format="markdown",
            sections=[
                ReportSectionItem(
                    heading="Summary",
                    content="Revenue is $2,945.00. Gross Profit is $1,525.50. Margin is 51.8%.",
                )
            ],
        ),
        is_approved=True,
    )
    assert valid_rep["status"] == "success"
    (WORKSPACE_ROOT / valid_rep["file_path"]).unlink(missing_ok=True)
    DatasetManager.clear_session(sid)
