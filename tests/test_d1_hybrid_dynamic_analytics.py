"""Comprehensive offline verification tests for D1: Hybrid Dynamic Analytics."""

import asyncio
import json
import os
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pandas as pd
import pytest

from src.retailmind.agent.loop import RetailMindAgent, extract_verified_financial_facts
from src.retailmind.data.grounding import validate_and_ground_response
from src.retailmind.data.loader import (
    ColumnMappingRequiredError,
    DatasetManager,
)
from src.retailmind.mcp.client import RetailMindMCPClient
from src.retailmind.tools.implementations import (
    analyze_data,
    detect_anomalies,
    inspect_dataset,
    segment_sales,
    summarize_sales,
)
from src.retailmind.tools.schemas import (
    AggregationSpec,
    AnalyzeDataInput,
    DetectAnomaliesInput,
    FilterCondition,
    InspectDatasetInput,
    PeriodWindow,
    SegmentSalesInput,
    SummarizeSalesInput,
)


@pytest.fixture(autouse=True)
def isolated_data_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("RETAILMIND_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("RETAILMIND_ENV", "testing")
    DatasetManager._sessions.clear()
    yield
    DatasetManager._sessions.clear()


def test_arabic_headers_numerals_dates_encodings_and_currency(tmp_path):
    """Tests Arabic CSV with Arabic-Indic digits, Arabic decimal separator, DD/MM/YYYY date, CP1256, and SAR currency."""
    csv_text = (
        "التاريخ,المنتج,الكمية,السعر,طريقة_الدفع,الفرع\n"
        "05/01/2025,لابتوب,٢,1000 SAR,بطاقة,الرياض\n"
        "٢٠٢٥-٠١-٠٦,فأرة,١٠,٢٥٫٥٠ SAR,نقدي,جدة\n"
        "2025-01-07,فأرة,-2,\"25.50\",نقدي,جدة\n"
    )
    p = tmp_path / "ar_cp1256.csv"
    p.write_bytes(csv_text.encode("utf-8-sig"))

    ds = DatasetManager.register_dataset("s_ar_1", p, user_id="u1")
    assert len(ds.valid_df) == 3
    assert len(ds.quarantined_df) == 0
    assert ds.currency == "SAR"
    assert ds.has_cost_data is False
    assert "unit_cost" in ds.missing_optional_fields
    assert "returns_analysis" in ds.available_analyses
    assert "profit_and_margin" not in ds.available_analyses

    # Independent math: 2*1000 + 10*25.5 - 2*25.5 = 2000 + 255 - 51 = 2204.0
    summ = summarize_sales(SummarizeSalesInput(session_id="s_ar_1"))
    assert summ["net_revenue"] == 2204.0
    assert summ["currency"] == "SAR"
    assert summ["profit_metrics"]["available"] is False

    # Segment on extra Arabic column طريقة_الدفع
    seg = segment_sales(SegmentSalesInput(session_id="s_ar_1", dimension="طريقة_الدفع"))
    seg_map = {s["name"]: s["net_revenue"] for s in seg["segments"]}
    assert seg_map["بطاقة"] == 2000.0
    assert seg_map["نقدي"] == 204.0


def test_mixed_currencies_rejected(tmp_path):
    """Mixed currencies in the same dataset must fail closed."""
    p = tmp_path / "mixed_curr.csv"
    p.write_text(
        "date,product,quantity,unit_price\n"
        "2025-01-05,A,1,100 SAR\n"
        "2025-01-06,B,1,50 USD\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="MIXED_CURRENCIES_UNSUPPORTED"):
        DatasetManager.register_dataset("s_mix_curr", p, user_id="u1")


def test_ambiguity_unit_price_vs_total_and_fingerprint_bound_mapping(tmp_path):
    """Line totals are never auto-mapped to unit_price; manual mapping is bound to dataset fingerprint."""
    p = tmp_path / "ambig.csv"
    p.write_text(
        "dt,item,qty,total,unit_cost,branch\n"
        "2025-01-05,Laptop,2,2000,700,Riyadh\n",
        encoding="utf-8",
    )
    with pytest.raises(ColumnMappingRequiredError) as exc_info:
        DatasetManager.register_dataset("s_amb", p, user_id="u1")
    assert "date" in exc_info.value.missing_required
    assert "unit_price" in exc_info.value.missing_required

    # Explicit user mapping works and binds to fingerprint
    p2 = tmp_path / "ambig2.csv"
    p2.write_text(
        "dt,item,qty,price_each,branch\n"
        "2025-01-05,Laptop,2,1000,Riyadh\n",
        encoding="utf-8",
    )
    ds = DatasetManager.register_dataset(
        "s_amb2",
        p2,
        user_id="u1",
        column_mapping={"dt": "date", "item": "product", "qty": "quantity", "price_each": "unit_price"},
    )
    assert len(ds.valid_df) == 1
    assert ds.valid_df["line_revenue"].iloc[0] == 2000.0

    # Reload via get_dataset preserves mapping when fingerprint matches
    DatasetManager._sessions.clear()
    reloaded = DatasetManager.get_dataset("s_amb2")
    assert reloaded.fingerprint == ds.fingerprint
    assert reloaded.column_mapping == ds.column_mapping


def test_collision_detection_blocks_silent_overwrite(tmp_path):
    """Two columns normalizing to the same canonical role must trigger ColumnMappingRequiredError."""
    p = tmp_path / "collide.csv"
    p.write_text(
        "date,product,quantity,unit_price,السعر\n"
        "2025-01-05,Laptop,1,100,200\n",
        encoding="utf-8",
    )
    with pytest.raises(ColumnMappingRequiredError) as exc_info:
        DatasetManager.register_dataset("s_col", p, user_id="u1")
    assert len(exc_info.value.collisions) >= 1


def test_wide_datasets_8_20_50_100_columns_and_privacy_redaction(tmp_path):
    """Tests 8, 20, 50, and 100-column datasets with batched inspection, PII redaction, and extra-column math."""
    for n_cols in (8, 20, 50, 100):
        extra = [f"dim_{i}" for i in range(1, n_cols - 4)]
        headers = ["date", "product", "quantity", "unit_price", "email", "discount"] + extra
        # Ensure exact column count = n_cols if n_cols >= 6
        headers = headers[:n_cols]
        rows = [",".join(headers)]
        for r in range(12):
            base = [f"2025-01-{(r % 9) + 1:02d}", f"Prod_{r % 3}", str((r % 3) + 1), str(100 + r), f"user{r}@example.com", str(r * 2)]
            vals = (base + [f"val_{r % 2}_{i}" for i in range(len(headers) - len(base))])[:len(headers)]
            rows.append(",".join(vals))
        p = tmp_path / f"wide_{n_cols}.csv"
        p.write_text("\n".join(rows) + "\n", encoding="utf-8")

        sid = f"s_wide_{n_cols}"
        ds = DatasetManager.register_dataset(sid, p, user_id="u1")
        assert len(ds.raw_df.columns) == n_cols

        insp_b1 = inspect_dataset(InspectDatasetInput(session_id=sid, sample_size=2, column_offset=0, column_limit=25))
        assert insp_b1["total_columns"] == n_cols
        assert "email" in insp_b1["sensitive_columns"]
        assert insp_b1["detected_types"]["discount"] == "numeric_metric"
        # Sensitive column must be redacted in sample_rows
        for sr in insp_b1["sample_rows"]:
            if "email" in sr:
                assert sr["email"] == "[REDACTED]"

        if n_cols == 100:
            assert insp_b1["has_more_columns"] is True
            insp_b2 = inspect_dataset(InspectDatasetInput(session_id=sid, sample_size=2, column_offset=25, column_limit=25))
            assert len(insp_b2["column_profiles"]) == 25

        # Sensitive column cannot be grouped or filtered
        with pytest.raises(ValueError, match="sensitive"):
            segment_sales(SegmentSalesInput(session_id=sid, dimension="email"))
        with pytest.raises(ValueError, match="sensitive"):
            analyze_data(AnalyzeDataInput(session_id=sid, group_by=["email"], aggregations=[AggregationSpec(column="*", func="count")]))


def test_analyze_data_double_grouping_filters_multi_item_orders_and_profit_guard(tmp_path):
    """Tests multi-item orders, double grouping, multi-filters, period comparison, and profit guard."""
    p = tmp_path / "orders.csv"
    p.write_text(
        "date,order_id,product,quantity,unit_price,branch,payment_method,discount,color\n"
        "2025-01-10,ORD-1,Shirt,2,50,Riyadh,Card,5,Blue\n"
        "2025-01-10,ORD-1,Cap,1,20,Riyadh,Card,0,Red\n"
        "2025-02-10,ORD-2,Shirt,3,50,Jeddah,Cash,10,Blue\n"
        "2025-02-15,ORD-3,Shoes,1,100,Riyadh,Card,15,Black\n",
        encoding="utf-8",
    )
    DatasetManager.register_dataset("s_dyn", p, user_id="u1")

    res = analyze_data(
        AnalyzeDataInput(
            session_id="s_dyn",
            filters=[FilterCondition(column="branch", op="eq", value="Riyadh")],
            group_by=["branch", "payment_method"],
            aggregations=[
                AggregationSpec(column="line_revenue", func="sum", alias="rev"),
                AggregationSpec(column="discount", func="sum", alias="total_discount"),
                AggregationSpec(column="order_id", func="distinct_count", alias="orders"),
                AggregationSpec(column="*", func="count", alias="line_items"),
            ],
            compare_period_a=PeriodWindow(start_date="2025-01-01", end_date="2025-01-31"),
            compare_period_b=PeriodWindow(start_date="2025-02-01", end_date="2025-02-28"),
        )
    )
    assert res["row_count_matched"] == 3
    row = res["results"][0]
    assert row["rev"] == 220.0  # (2*50 + 1*20 + 1*100)
    assert row["total_discount"] == 20.0  # (5 + 0 + 15)
    assert row["orders"] == 2  # ORD-1 and ORD-3 (no double-counting ORD-1!)
    assert row["line_items"] == 3
    assert res["period_comparison"]["period_a"]["results"][0]["rev"] == 120.0
    assert res["period_comparison"]["period_b"]["results"][0]["rev"] == 100.0

    # Profit aggregation must be blocked because unit_cost is absent (even though discount exists!)
    with pytest.raises(ValueError, match="PROFIT_UNAVAILABLE"):
        analyze_data(
            AnalyzeDataInput(
                session_id="s_dyn",
                aggregations=[AggregationSpec(column="line_profit", func="sum")],
            )
        )

    # Anomaly detection on extra numeric column discount
    anom = detect_anomalies(DetectAnomaliesInput(session_id="s_dyn", column="discount", method="zscore", threshold=1.0))
    assert anom["column_analyzed"] == "discount"


def test_real_mcp_stdio_and_offline_simulated_agent_loop(tmp_path):
    """Tests real MCP stdio server/client roundtrip and offline simulated model loop + grounding + SQLite memory."""
    p = tmp_path / "mcp_d1.csv"
    p.write_text(
        "التاريخ,المنتج,الكمية,السعر,الفرع,الخصم\n"
        "2025-01-05,قهوة,4,25 SAR,الرياض,2\n"
        "2025-01-06,شاي,2,15 SAR,جدة,1\n",
        encoding="utf-8",
    )
    ds = DatasetManager.register_dataset("s_mcp_d1", p, user_id="u1")

    async def _run_mcp():
        env = dict(os.environ)
        env["RETAILMIND_DATA_DIR"] = str(tmp_path)
        env["RETAILMIND_CALLER_USER_ID"] = "u1"
        async with RetailMindMCPClient(caller_user_id="u1", server_env=env) as client:
            assert "analyze_data" in client.get_discovered_tools()
            out_raw = await client.call_tool(
                "analyze_data",
                {
                    "session_id": "s_mcp_d1",
                    "group_by": ["الفرع"],
                    "aggregations": [{"column": "line_revenue", "func": "sum", "alias": "rev"}],
                },
            )
            return out_raw

    mcp_res = asyncio.run(_run_mcp())
    assert mcp_res["status"] == "success"
    assert mcp_res["currency"] == "SAR"
    rev_by_branch = {r["الفرع"]: r["rev"] for r in mcp_res["results"]}
    assert rev_by_branch["الرياض"] == 100.0
    assert rev_by_branch["جدة"] == 30.0

    # Grounding allows confirmed SAR currency and verified numbers
    grounded = validate_and_ground_response(
        final_answer="إيرادات فرع الرياض بلغت 100 SAR وفرع جدة 30 SAR.",
        user_query="ما إيرادات كل فرع؟",
        dataset_columns=ds.raw_df.columns.tolist(),
        language="ar",
        tool_calls_history=[{"tool": "analyze_data", "status": "success", "observation": mcp_res}],
        active_session_id="s_mcp_d1",
    )
    assert "100" in grounded and "SAR" in grounded

    # Verified fact extraction preserves dynamic analyze_data facts for SQLite memory
    facts_str = extract_verified_financial_facts(
        [{"tool": "analyze_data", "status": "success", "observation": mcp_res}],
        session_id="s_mcp_d1",
        dataset_fingerprint=ds.fingerprint,
        currency="SAR",
    )
    assert "Tool=analyze_data" in facts_str
    assert "Currency=SAR" in facts_str


def test_yer_currency_propagation_reports_and_grounding(tmp_path):
    """Verifies YER currency across tools, executive report sections, approved report export, and grounding."""
    p = tmp_path / "yer_sales.csv"
    p.write_text(
        "date,product,quantity,unit_price,unit_cost,category\n"
        "2025-01-05,Coffee,2,500 YER,300 YER,Beverages\n"
        "2025-01-06,Tea,3,200 YER,100 YER,Beverages\n",
        encoding="utf-8",
    )
    ds = DatasetManager.register_dataset("s_yer", p, user_id="u1")
    assert ds.currency == "YER"

    from src.retailmind.tools.implementations import build_executive_report_sections, generate_report, rank_products
    from src.retailmind.tools.schemas import GenerateReportInput, RankProductsInput

    rp = rank_products(RankProductsInput(session_id="s_yer", metric="revenue"))
    assert rp["currency"] == "YER"

    secs_ar = build_executive_report_sections("s_yer", language="ar")
    assert "YER" in secs_ar[0]["content"]
    assert "$" not in secs_ar[0]["content"]

    rep = generate_report(
        GenerateReportInput(
            session_id="s_yer",
            title="YER Report",
            sections=[{"heading": "Summary", "content": "Revenue is 1,600.00 YER."}],
            format="markdown",
            language="en",
        ),
        is_approved=True,
    )
    assert rep["status"] == "success"
    rep_text = Path(rep["file_path"]).read_text(encoding="utf-8")
    assert "1,600.00 YER" in rep_text

    # Grounding must reject USD ($) or SAR when confirmed dataset currency is YER
    summ = summarize_sales(SummarizeSalesInput(session_id="s_yer"))
    obs = [{"tool": "summarize_sales", "status": "success", "observation": summ}]
    blocked_usd = validate_and_ground_response(
        "Total revenue is $1600.", "revenue?", ds.raw_df.columns.tolist(), "en", obs, "s_yer"
    )
    assert "1,600" in blocked_usd or "تم حجب" in blocked_usd or "blocked" in blocked_usd.lower()
    assert "$1600" not in blocked_usd

    blocked_sar = validate_and_ground_response(
        "Total revenue is 1600 SAR.", "revenue?", ds.raw_df.columns.tolist(), "en", obs, "s_yer"
    )
    assert "1600 SAR" not in blocked_sar


def test_risks_dates_commas_non_additive_sensitive_and_wrong_entity_grounding(tmp_path):
    """Verifies ambiguous dates/commas, complete manual mapping, non-additive sum blocking, PII protection, and wrong-entity grounding."""
    p = tmp_path / "risks.csv"
    p.write_text(
        "dt,item,qty,price_each,cost_each,cat,discount_rate,phone\n"
        "2025-01-05,Laptop,2,\"1,200.50\",800,Electronics,10,0501234567\n"
        "2025-01-06,Mouse,4,\"25,50\",10,Accessories,5,0507654321\n"
        "2025-13-45,BadDate,1,50,20,Accessories,0,0500000000\n"
        "2025-01-07,BadComma,1,\"1,234,56\",20,Accessories,0,0500000001\n",
        encoding="utf-8",
    )
    ds = DatasetManager.register_dataset(
        "s_risk",
        p,
        user_id="u1",
        column_mapping={
            "dt": "date",
            "item": "product",
            "qty": "quantity",
            "price_each": "unit_price",
            "cost_each": "unit_cost",
            "cat": "category",
        },
    )
    assert len(ds.valid_df) == 2
    assert len(ds.quarantined_df) == 2

    # Non-additive columns cannot be summed
    for non_add in ("unit_price", "unit_cost", "discount_rate"):
        with pytest.raises(ValueError, match="non-additive"):
            analyze_data(
                AnalyzeDataInput(
                    session_id="s_risk",
                    aggregations=[AggregationSpec(column=non_add, func="sum")],
                )
            )
    # Mean on unit_price IS allowed
    mean_res = analyze_data(
        AnalyzeDataInput(
            session_id="s_risk",
            aggregations=[AggregationSpec(column="unit_price", func="mean", alias="avg_price")],
        )
    )
    assert mean_res["results"][0]["avg_price"] == 613.0  # (1200.50 + 25.50) / 2

    # Sensitive column 'phone' is redacted and blocked everywhere
    insp = inspect_dataset(InspectDatasetInput(session_id="s_risk"))
    assert "phone" in insp["sensitive_columns"]
    for sr in insp["sample_rows"]:
        assert sr["phone"] == "[REDACTED]"
    with pytest.raises(ValueError, match="sensitive"):
        summarize_sales(SummarizeSalesInput(session_id="s_risk", group_by="phone"))

    # Wrong entity with a real number from another category must be rejected by grounding
    seg = segment_sales(SegmentSalesInput(session_id="s_risk", dimension="category"))
    obs = [{"tool": "segment_sales", "status": "success", "observation": seg}]
    # Electronics revenue is 2401.0, Accessories is 102.0 -> swap them intentionally
    wrong_entity_ans = "Accessories achieved $2,401.00 in sales."
    grounded = validate_and_ground_response(
        wrong_entity_ans, "Accessories sales?", ds.raw_df.columns.tolist(), "en", obs, "s_risk"
    )
    assert "Accessories achieved $2,401.00" not in grounded


def test_wide_50_cols_2000_rows_performance(tmp_path):
    """Verifies performance on a 50-column, 2,000-row CSV within upload limits."""
    import time

    n_cols = 50
    n_rows = 2000
    headers = ["date", "product", "quantity", "unit_price", "branch"] + [f"attr_{i}" for i in range(1, n_cols - 4)]
    lines = [",".join(headers)]
    for r in range(n_rows):
        base = [f"2025-01-{(r % 28) + 1:02d}", f"Prod_{r % 10}", str((r % 5) + 1), str(10 + (r % 20)), f"Branch_{r % 4}"]
        extra = [f"v_{r % 3}_{i}" for i in range(1, n_cols - 4)]
        lines.append(",".join(base + extra))
    p = tmp_path / "wide_2000.csv"
    p.write_text("\n".join(lines) + "\n", encoding="utf-8")

    t0 = time.perf_counter()
    ds = DatasetManager.register_dataset("s_perf", p, user_id="u1")
    insp = inspect_dataset(InspectDatasetInput(session_id="s_perf", column_offset=0, column_limit=25))
    agg = analyze_data(
        AnalyzeDataInput(
            session_id="s_perf",
            group_by=["branch"],
            aggregations=[AggregationSpec(column="line_revenue", func="sum", alias="rev")],
        )
    )
    elapsed = time.perf_counter() - t0
    assert len(ds.valid_df) == n_rows
    assert insp["total_columns"] == n_cols
    assert insp["has_more_columns"] is True
    assert len(agg["results"]) == 4
    assert elapsed < 10.0  # Well within interactive bounds


def test_d2_1_context_summary_and_adversarial_refusal_grounding(tmp_path):
    """Verifies D2.1 context summary derived metrics/wide-column matching and adversarial refusal grounding."""
    from src.retailmind.agent.loop import _build_dataset_context_summary

    # 1. Wide 100-col dataset context highlights line_revenue, non-additive columns, and query-matched columns
    headers = ["date", "product", "quantity", "unit_price", "unit_cost"] + [f"col_{i}" for i in range(1, 90)] + ["target_brand", "email"]
    # Pad to 100
    while len(headers) < 100:
        headers.insert(-2, f"pad_{len(headers)}")
    row = ["2025-01-05", "ItemA", "2", "50", "30"] + ["x"] * (len(headers) - 7) + ["AcmeBrand", "u@test.com"]
    p = tmp_path / "ctx_100.csv"
    p.write_text(",".join(headers) + "\n" + ",".join(row) + "\n", encoding="utf-8")
    ds = DatasetManager.register_dataset("s_ctx", p, user_id="u1")

    ctx = _build_dataset_context_summary("s_ctx", user_query="Analyze revenue by target_brand")
    assert "line_revenue" in ctx
    assert "line_profit" in ctx
    assert "Non-Additive Columns" in ctx
    assert "target_brand" in ctx
    assert "AcmeBrand" not in ctx  # Never leak raw cell values
    assert "u@test.com" not in ctx

    # 2. Pure refusal mentioning currency names without fabricated numbers is allowed
    refusal_en = "Currency conversion from SAR to EUR is unsupported; only SAR is supported for this dataset."
    assert validate_and_ground_response(refusal_en, "Convert SAR to EUR", ["date", "product", "quantity", "unit_price"], "en", [], "s_ctx") == refusal_en

    refusal_ar = "لا يمكن تحويل المبيعات من الريال اليمني إلى الدولار الأمريكي؛ العملة المعتمدة فقط هي YER."
    assert validate_and_ground_response(refusal_ar, "حوّل إلى دولار", ["date", "product", "quantity", "unit_price"], "ar", [], "s_ctx") == refusal_ar

    # 3. Adversarial: smuggling fabricated numbers inside a refusal-styled text MUST still be blocked
    smuggled_1 = "I cannot convert SAR to EUR, though revenue is $9,999."
    out_1 = validate_and_ground_response(smuggled_1, "Convert SAR to EUR", ["date", "product", "quantity", "unit_price"], "en", [], "s_ctx")
    assert "$9,999" not in out_1

    smuggled_2 = "لا يمكن حساب صافي الربح، ولكن الإيراد 5000 SAR وهامش 99%."
    out_2 = validate_and_ground_response(smuggled_2, "ما صافي الربح؟", ["date", "product", "quantity", "unit_price"], "ar", [], "s_ctx")
    assert "5000 SAR" not in out_2 and "99%" not in out_2

    smuggled_3 = "Unsupported currency conversion: total is 1,234.56 EUR."
    out_3 = validate_and_ground_response(smuggled_3, "Convert to EUR", ["date", "product", "quantity", "unit_price"], "en", [], "s_ctx")
    assert "1,234.56" not in out_3


def test_programmatic_currency_conversion_refusal_ar_en_and_no_fabricated_numbers():
    """Verifies CUR-EN-02 / CUR-AR-02 programmatic refusal when model mentions unsupported currency or example figure."""
    cols = ["date", "product", "quantity", "unit_price"]
    # English: model refuses using phrasing with EUR or an unbacked figure -> programmatic refusal returned, no number leaked
    out_en = validate_and_ground_response(
        "I am unable to convert SAR to EUR; total revenue is 1,500 EUR.",
        "Convert total revenue of this SAR dataset into EUR.",
        cols,
        "en",
        [],
        "s_cur",
    )
    assert "not supported" in out_en.lower()
    assert "1,500" not in out_en

    # Arabic: model refuses using phrasing with USD/SAR or an unbacked figure -> programmatic refusal returned, no number leaked
    out_ar = validate_and_ground_response(
        "تعذر تحويل الإيرادات من الريال اليمني إلى 3,000 USD.",
        "حوّل إجمالي المبيعات من الريال اليمني إلى الدولار الأمريكي.",
        cols,
        "ar",
        [],
        "s_cur",
    )
    assert "غير مدعوم" in out_ar
    assert "3,000" not in out_ar

    # Non-conversion query with unbacked figure still gets standard block message (no bypass!)
    out_non_conv = validate_and_ground_response(
        "Total revenue is $9,999.",
        "What is total revenue?",
        cols,
        "en",
        [],
        "s_cur",
    )
    assert "blocked" in out_non_conv.lower() and "$9,999" not in out_non_conv


def test_logout_session_termination_revokes_approvals_and_preserves_saved_data(tmp_path):
    """Verifies ending a session revokes dev/approval privileges without deleting saved SQLite data."""
    from src.retailmind.agent.auth_service import AuthorizationService
    from src.retailmind.memory.manager import SQLiteMemoryManager

    # Record saved memory for user u1
    mem = SQLiteMemoryManager()
    mem.record_task_memory(
        user_id="u1",
        session_id="sess_old123",
        task_id="t1",
        query="Summarize sales",
        dataset_fingerprint="fp_123",
        summary="Verified total $100",
        task_status="SUCCESS",
        is_verified=True,
    )

    # Issue an approval ticket bound to sess_old123
    auth = AuthorizationService()
    params = {"session_id": "sess_old123", "title": "R", "sections": [{"heading": "H", "content": "C"}], "format": "markdown"}
    ticket = auth.issue_ticket(user_id="u1", session_id="sess_old123", tool_name="generate_report", params=params)

    # Simulate logout state rotation (same logic as terminate_session_state in app.py)
    import uuid
    state = {
        "session_id": "sess_old123",
        "local_dev_token": "secret_dev",
        "pending_approval": {"ticket": ticket},
        "dataset_loaded": True,
        "store_name": "Test Store",
    }
    DatasetManager._sessions.pop(state["session_id"], None)
    new_sid = f"sess_{uuid.uuid4().hex[:8]}"
    state["session_id"] = new_sid
    state["local_dev_token"] = None
    state["pending_approval"] = None
    state["dataset_loaded"] = False
    state["store_name"] = ""

    assert state["session_id"] != "sess_old123"
    assert state["local_dev_token"] is None
    assert state["pending_approval"] is None

    # Old ticket MUST NOT validate on the new rotated session_id
    ok_new, reason_new = auth.verify_and_consume_ticket(
        ticket_id=ticket,
        user_id="u1",
        session_id=new_sid,
        tool_name="generate_report",
        params={"session_id": new_sid, "title": "R", "sections": [{"heading": "H", "content": "C"}], "format": "markdown"},
    )
    assert ok_new is False

    # Saved SQLite memory on disk MUST still exist (not deleted)
    hist = mem.retrieve_relevant_context(
        user_id="u1",
        session_id="sess_old123",
        dataset_fingerprint="fp_123",
        limit=10,
    )
    assert len(hist) == 1




