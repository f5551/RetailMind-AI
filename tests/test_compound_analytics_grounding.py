"""Local deterministic verification for Compound Analytics, Grounding, and UI Verification Badges."""

from pathlib import Path
import pandas as pd
import pytest

from src.retailmind.data.loader import DatasetManager
from src.retailmind.data.grounding import evaluate_and_ground_response, validate_and_ground_response
from src.retailmind.tools.implementations import analyze_data, segment_sales
from src.retailmind.tools.schemas import AggregationSpec, AnalyzeDataInput, SegmentSalesInput


ARABIC_SAMPLE_SNAPSHOT = Path(__file__).resolve().parent.parent / "data" / "snapshots" / "snapshot_sess_21ef7dd5.csv"


def _create_isolated_arabic_dataset(tmp_path: Path, monkeypatch) -> tuple[str, str, Path]:
    monkeypatch.setenv("RETAILMIND_DATA_DIR", str(tmp_path / "rm_data"))
    monkeypatch.setenv("RETAILMIND_LOCAL_DEV_SECRET", "test-secret")
    DatasetManager._sessions.clear()

    if ARABIC_SAMPLE_SNAPSHOT.exists():
        csv_path = tmp_path / "RetailMind_Arabic_Sample.csv"
        csv_path.write_bytes(ARABIC_SAMPLE_SNAPSHOT.read_bytes())
    else:
        # Self-contained fallback with identical schema & multi-branch/payment rows
        csv_path = tmp_path / "RetailMind_Arabic_Sample.csv"
        csv_path.write_text(
            "order_id,date,product,category,quantity,unit_price,unit_cost,الفرع,طريقة الدفع,اللون\n"
            "O1,2026-01-05,A,Cat1,10,100,55,جدة,بطاقة,أسود\n"
            "O2,2026-01-06,B,Cat1,9,62.8889,34.4444,جدة,بطاقة,أبيض\n"
            "O3,2026-01-07,C,Cat2,10,114.5,64.25,الرياض,نقدي,أسود\n"
            "O4,2026-01-08,D,Cat2,12,80.5833,43.1667,جدة,نقدي,أزرق\n"
            "O5,2026-01-09,E,Cat1,10,52.0,25.5,الرياض,بطاقة,أزرق\n",
            encoding="utf-8",
        )

    sess_id = "sess_compound_test"
    user_id = "user_compound_test"
    DatasetManager.register_dataset(sess_id, csv_path, user_id=user_id)
    return sess_id, user_id, csv_path


def test_compound_analyze_data_matches_segment_sales_and_independent_reference(tmp_path: Path, monkeypatch):
    sess_id, _, _ = _create_isolated_arabic_dataset(tmp_path, monkeypatch)

    # Independent pandas reference calculation
    ds = DatasetManager.get_dataset(sess_id)
    df = ds.valid_df.copy()
    ref = {}
    for (branch, pay), g in df.groupby(["الفرع", "طريقة الدفع"]):
        rev = round(float(g["line_revenue"].sum()), 2)
        gp = round(float(g["line_profit"].sum()), 2)
        gm = round((gp / rev) * 100.0, 2) if rev > 0 else 0.0
        units = round(float(g["quantity"].sum()), 2)
        orders = int(g["order_id"].nunique())
        ref[(branch, pay)] = (units, rev, gp, gm, orders)

    # Tool 1: analyze_data with derived_metrics (and auto-derived margin)
    res_dyn = analyze_data(
        AnalyzeDataInput(
            session_id=sess_id,
            group_by=["الفرع", "طريقة الدفع"],
            aggregations=[
                AggregationSpec(column="quantity", func="sum", alias="net_units"),
                AggregationSpec(column="line_revenue", func="sum", alias="net_revenue"),
                AggregationSpec(column="line_profit", func="sum", alias="gross_profit"),
                AggregationSpec(column="order_id", func="distinct_count", alias="unique_orders"),
            ],
            derived_metrics=["gross_margin_percentage"],
            sort_by="gross_profit",
        )
    )

    # Tool 2: segment_sales reference
    res_seg = segment_sales(
        SegmentSalesInput(session_id=sess_id, dimension="الفرع", secondary_dimension="طريقة الدفع")
    )

    assert res_dyn["status"] == "success"
    assert res_dyn["group_by"] == ["الفرع", "طريقة الدفع"]
    assert len(res_dyn["results"]) == len(ref)

    seg_by_name = {s["name"]: s for s in res_seg["segments"]}
    for row in res_dyn["results"]:
        key = (row["الفرع"], row["طريقة الدفع"])
        ref_units, ref_rev, ref_gp, ref_gm, ref_orders = ref[key]
        assert round(row["net_units"], 2) == ref_units
        assert round(row["net_revenue"], 2) == ref_rev
        assert round(row["gross_profit"], 2) == ref_gp
        assert round(row["gross_margin_percentage"], 2) == ref_gm
        assert row["unique_orders"] == ref_orders

        seg_match = seg_by_name[f"{key[0]} | {key[1]}"]
        assert seg_match["gross_margin_percentage"] == row["gross_margin_percentage"]
        assert seg_match["net_revenue"] == row["net_revenue"]
        assert seg_match["gross_profit"] == row["gross_profit"]


def test_grounding_accepts_valid_compound_table_and_blocks_swapped_or_wrong_numbers(tmp_path: Path, monkeypatch):
    sess_id, _, _ = _create_isolated_arabic_dataset(tmp_path, monkeypatch)
    res_dyn = analyze_data(
        AnalyzeDataInput(
            session_id=sess_id,
            group_by=["الفرع", "طريقة الدفع"],
            aggregations=[
                AggregationSpec(column="quantity", func="sum", alias="net_units"),
                AggregationSpec(column="line_revenue", func="sum", alias="net_revenue"),
                AggregationSpec(column="line_profit", func="sum", alias="gross_profit"),
                AggregationSpec(column="order_id", func="distinct_count", alias="unique_orders"),
            ],
            derived_metrics=["gross_margin_percentage"],
            sort_by="gross_profit",
        )
    )
    tc_hist = [{"tool": "analyze_data", "status": "success", "observation": res_dyn}]
    cols = DatasetManager.get_dataset(sess_id).raw_df.columns.tolist()
    curr = res_dyn["currency"]

    # Build valid Markdown table from exact tool results
    lines = ["| الفرع | طريقة الدفع | صافي الوحدات | صافي الإيرادات | إجمالي الربح | هامش الربح | الطلبات الفريدة |", "|---|---|---|---|---|---|---|"]
    for r in res_dyn["results"]:
        lines.append(
            f"| {r['الفرع']} | {r['طريقة الدفع']} | {r['net_units']} | {r['net_revenue']} {curr} | {r['gross_profit']} {curr} | {r['gross_margin_percentage']}% | {r['unique_orders']} |"
        )
    valid_answer = "\n".join(lines)

    eval_ok = evaluate_and_ground_response(
        final_answer=valid_answer,
        user_query="حلل أداء المبيعات حسب الفرع وطريقة الدفع معًا",
        dataset_columns=cols,
        language="ar",
        tool_calls_history=tc_hist,
        active_session_id=sess_id,
    )
    assert eval_ok["verification_status"] == "VERIFIED", eval_ok
    assert eval_ok["contradictions"] == []

    # Wrong margin percentage -> BLOCKED
    wrong_margin_answer = valid_answer.replace(f"{res_dyn['results'][0]['gross_margin_percentage']}%", "77.77%")
    eval_wrong = evaluate_and_ground_response(
        final_answer=wrong_margin_answer,
        user_query="حلل أداء المبيعات حسب الفرع وطريقة الدفع معًا",
        dataset_columns=cols,
        language="ar",
        tool_calls_history=tc_hist,
        active_session_id=sess_id,
    )
    assert eval_wrong["verification_status"] == "BLOCKED"
    assert len(eval_wrong["contradictions"]) >= 1

    # Swapped margin percentage between group 0 and group 1 -> BLOCKED!
    r0_gm = f"{res_dyn['results'][0]['gross_margin_percentage']}%"
    r1_gm = f"{res_dyn['results'][1]['gross_margin_percentage']}%"
    if r0_gm != r1_gm:
        row0_swapped = lines[2].replace(r0_gm, r1_gm)
        swapped_answer = "\n".join([lines[0], lines[1], row0_swapped] + lines[3:])
        eval_swap = evaluate_and_ground_response(
            final_answer=swapped_answer,
            user_query="حلل أداء المبيعات حسب الفرع وطريقة الدفع معًا",
            dataset_columns=cols,
            language="ar",
            tool_calls_history=tc_hist,
            active_session_id=sess_id,
        )
        assert eval_swap["verification_status"] == "BLOCKED"


def test_analyze_data_1d_2d_3d_grouping_and_edge_cases(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("RETAILMIND_DATA_DIR", str(tmp_path / "rm_data"))
    monkeypatch.setenv("RETAILMIND_LOCAL_DEV_SECRET", "test-secret")
    DatasetManager._sessions.clear()

    # 1. Zero & Negative net revenue (net returns) + 3-column group_by
    edge_csv = tmp_path / "edge.csv"
    edge_csv.write_text(
        "order_id,date,product,category,region,channel,quantity,unit_price,unit_cost\n"
        "O1,2026-01-01,P1,C1,R1,Web,2,50,30\n"
        "O2,2026-01-02,P2,C1,R1,POS,1,100,40\n"
        "O2,2026-01-02,P2,C1,R1,POS,-1,100,40\n"
        "O3,2026-01-03,P3,C2,R2,POS,-2,50,20\n",
        encoding="utf-8",
    )
    sess_edge = "sess_edge_01"
    DatasetManager.register_dataset(sess_edge, edge_csv, user_id="u_edge")

    for g_cols in (["region"], ["region", "channel"], ["category", "region", "channel"]):
        res = analyze_data(
            AnalyzeDataInput(
                session_id=sess_edge,
                group_by=g_cols,
                aggregations=[
                    AggregationSpec(column="line_revenue", func="sum", alias="net_revenue"),
                    AggregationSpec(column="line_profit", func="sum", alias="gross_profit"),
                ],
                derived_metrics=["gross_margin_percentage"],
            )
        )
        assert res["group_by"] == g_cols
        assert res["has_cost_data"] is True

    res_3d = analyze_data(
        AnalyzeDataInput(
            session_id=sess_edge,
            group_by=["category", "region", "channel"],
            aggregations=[
                AggregationSpec(column="line_revenue", func="sum", alias="net_revenue"),
                AggregationSpec(column="line_profit", func="sum", alias="gross_profit"),
            ],
            derived_metrics=["gross_margin_percentage"],
        )
    )
    by_key = {(r["category"], r["region"], r["channel"]): r for r in res_3d["results"]}
    assert by_key[("C1", "R1", "Web")]["gross_margin_percentage"] == 40.0
    assert by_key[("C1", "R1", "POS")]["gross_margin_percentage"] == 0.0
    assert by_key[("C2", "R2", "POS")]["gross_margin_percentage"] is None

    # 2. Missing unit_cost -> gross_margin_percentage unavailable (None) + explicit note
    nocost_csv = tmp_path / "nocost.csv"
    nocost_csv.write_text(
        "order_id,date,product,region,quantity,unit_price\n"
        "O1,2026-01-01,P1,R1,3,100\n",
        encoding="utf-8",
    )
    sess_nc = "sess_nc_01"
    DatasetManager.register_dataset(sess_nc, nocost_csv, user_id="u_edge")
    res_nc = analyze_data(
        AnalyzeDataInput(
            session_id=sess_nc,
            group_by=["region"],
            aggregations=[AggregationSpec(column="line_revenue", func="sum", alias="net_revenue")],
            derived_metrics=["gross_margin_percentage"],
        )
    )
    assert res_nc["has_cost_data"] is False
    assert res_nc["profit_status"] == "UNAVAILABLE"
    assert res_nc["results"][0]["gross_margin_percentage"] is None
    assert any("PROFIT_UNAVAILABLE" in n for n in res_nc["notes"])


def test_ui_verification_badges_match_status_ar_and_en():
    from app import render_dynamic_execution_stepper

    base_hist = [{"turn": 1, "tool": "analyze_data", "status": "success"}]

    # VERIFIED -> green check + نتائج موثقة / Verified Results
    html_v_ar = render_dynamic_execution_stepper({"tool_calls_history": base_hist, "verification_status": "VERIFIED", "is_verified": True}, "ar")
    html_v_en = render_dynamic_execution_stepper({"tool_calls_history": base_hist, "verification_status": "VERIFIED", "is_verified": True}, "en")
    assert "نتائج موثقة" in html_v_ar
    assert "Verified Results" in html_v_en

    # PARTIAL -> amber + تم التحقق من بعض النتائج / Partially Verified
    html_p_ar = render_dynamic_execution_stepper({"tool_calls_history": base_hist, "verification_status": "PARTIAL", "is_verified": False}, "ar")
    html_p_en = render_dynamic_execution_stepper({"tool_calls_history": base_hist, "verification_status": "PARTIAL", "is_verified": False}, "en")
    assert "تم التحقق من بعض النتائج" in html_p_ar
    assert "Partially Verified" in html_p_en

    # BLOCKED -> red + تعذر التحقق من النتائج / Results Could Not Be Verified (NO green verified!)
    html_b_ar = render_dynamic_execution_stepper({"tool_calls_history": base_hist, "verification_status": "BLOCKED", "is_verified": False}, "ar")
    html_b_en = render_dynamic_execution_stepper({"tool_calls_history": base_hist, "verification_status": "BLOCKED", "is_verified": False}, "en")
    assert "تعذر التحقق من النتائج" in html_b_ar
    assert "Results Could Not Be Verified" in html_b_en
    assert "نتائج موثقة" not in html_b_ar

    # FAILED -> red + تعذر إكمال التحليل / Analysis Could Not Be Completed
    html_f_ar = render_dynamic_execution_stepper({"tool_calls_history": base_hist, "verification_status": "FAILED", "is_verified": False}, "ar")
    html_f_en = render_dynamic_execution_stepper({"tool_calls_history": base_hist, "verification_status": "FAILED", "is_verified": False}, "en")
    assert "تعذر إكمال التحليل" in html_f_ar
    assert "Analysis Could Not Be Completed" in html_f_en
    assert "نتائج موثقة" not in html_f_ar
