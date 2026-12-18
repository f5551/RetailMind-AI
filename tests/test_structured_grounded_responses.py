import json
from types import SimpleNamespace

from src.retailmind.agent.loop import RetailMindAgent
from src.retailmind.data.grounding import (
    _format_verified_summary,
    compose_structured_grounded_response,
    render_grounded_data_blocks,
)
from src.retailmind.data.loader import DatasetManager
from src.retailmind.memory.manager import SQLiteMemoryManager
from src.retailmind.ui.i18n import t


def _make_sum_obs(
    start_date: str,
    end_date: str,
    net_rev: float,
    gp: float,
    gm: float,
    units: int,
    orders: int,
    ret_val: float,
    ret_rate: float,
    currency: str = "SAR",
):
    return {
        "currency": currency,
        "date_filter": {"start_date": start_date, "end_date": end_date},
        "net_revenue": net_rev,
        "net_units": units,
        "total_orders": orders,
        "profit_metrics": {
            "available": True,
            "gross_profit": gp,
            "gross_margin_percentage": gm,
        },
        "returns_metrics": {
            "returns_value": ret_val,
            "return_rate_percentage_of_gross_sales": ret_rate,
        },
        "dataset_fingerprint": "fp_retail_2026",
        "filters": [],
    }


def test_structured_multi_month_with_return_rate_and_growth_verified():
    tool_history = [
        {
            "tool": "summarize_sales",
            "status": "success",
            "observation": _make_sum_obs("2026-09-01", "2026-09-30", 180000.0, 54000.0, 30.0, 420, 190, 3200.0, 1.75),
        },
        {
            "tool": "summarize_sales",
            "status": "success",
            "observation": _make_sum_obs("2026-10-01", "2026-10-31", 216000.0, 64800.0, 30.0, 500, 230, 4100.0, 1.86),
        },
        {
            "tool": "summarize_sales",
            "status": "success",
            "observation": _make_sum_obs("2026-11-01", "2026-11-30", 194400.0, 58320.0, 30.0, 450, 210, 4088.0, 2.06),
        },
    ]
    raw_json = json.dumps(
        {
            "summary": "تحليل الأداء الشهري من سبتمبر إلى نوفمبر 2026 بالريال السعودي (SAR).",
            "insights": [
                "سجّل أكتوبر أعلى صافي إيرادات بقيمة 216,000.00 SAR، بينما انخفضت مبيعات نوفمبر بنسبة -10.0% مع معدل مرتجعات 2.06%.",
                "ارتفعت المبيعات في أكتوبر مقارنة بسبتمبر بنسبة +20.0%.",
            ],
            "recommendations": [
                "مراجعة أسباب ارتفاع المرتجعات في نوفمبر للحفاظ على هامش الربح."
            ],
        },
        ensure_ascii=False,
    )

    res = compose_structured_grounded_response(
        raw_final_answer=raw_json,
        user_query="قارن بين سبتمبر وأكتوبر ونوفمبر",
        dataset_columns=["date", "product", "quantity", "unit_price", "unit_cost"],
        language="ar",
        tool_calls_history=tool_history,
    )

    assert res["verification_status"] == "VERIFIED", res["contradictions"]
    assert "2026-09-01 .. 2026-09-30" in res["final_answer"]
    assert "2026-10-01 .. 2026-10-31" in res["final_answer"]
    assert "2026-11-01 .. 2026-11-30" in res["final_answer"]
    assert "+20.0%" in res["final_answer"]
    assert "-10.0%" in res["final_answer"]
    assert "2.06%" in res["final_answer"]
    assert "### أبرز الاستنتاجات" in res["final_answer"]
    assert "### التوصيات" in res["final_answer"]


def test_structured_false_ranking_and_swapped_number_isolated_as_partial():
    tool_history = [
        {
            "tool": "summarize_sales",
            "status": "success",
            "observation": _make_sum_obs("2026-09-01", "2026-09-30", 180000.0, 54000.0, 30.0, 420, 190, 3200.0, 1.75),
        },
        {
            "tool": "summarize_sales",
            "status": "success",
            "observation": _make_sum_obs("2026-10-01", "2026-10-31", 216000.0, 64800.0, 30.0, 500, 230, 4100.0, 1.86),
        },
        {
            "tool": "summarize_sales",
            "status": "success",
            "observation": _make_sum_obs("2026-11-01", "2026-11-30", 194400.0, 58320.0, 30.0, 450, 210, 4088.0, 2.06),
        },
    ]
    raw_json = json.dumps(
        {
            "summary": "ملخص الأداء الشهري لسبتمبر وأكتوبر ونوفمبر.",
            "insights": [
                "نوفمبر هو أعلى شهر إيرادات في الربع.",  # False qualitative ranking (Oct > Nov)
                "بلغت إيرادات سبتمبر 999,999 SAR.",  # Fabricated number
                "حقق أكتوبر أعلى صافي إيرادات بقيمة 216,000.00 SAR.",  # Valid insight
            ],
            "recommendations": [],
        },
        ensure_ascii=False,
    )

    res = compose_structured_grounded_response(
        raw_final_answer=raw_json,
        user_query="قارن بين سبتمبر وأكتوبر ونوفمبر",
        dataset_columns=["date", "product", "quantity", "unit_price", "unit_cost"],
        language="ar",
        tool_calls_history=tool_history,
    )

    assert res["verification_status"] == "PARTIAL"
    assert len(res["contradictions"]) >= 2
    assert "2026-09-01 .. 2026-09-30" in res["final_answer"]
    assert "2026-10-01 .. 2026-10-31" in res["final_answer"]
    assert "2026-11-01 .. 2026-11-30" in res["final_answer"]
    assert "999,999" not in res["final_answer"]
    assert "نوفمبر هو أعلى شهر إيرادات" not in res["final_answer"]
    assert "216,000.00 SAR" in res["final_answer"]


def test_structured_currency_and_period_swap_isolated():
    tool_history = [
        {
            "tool": "summarize_sales",
            "status": "success",
            "observation": _make_sum_obs("2026-09-01", "2026-09-30", 180000.0, 54000.0, 30.0, 420, 190, 3200.0, 1.75, currency="SAR"),
        },
        {
            "tool": "summarize_sales",
            "status": "success",
            "observation": _make_sum_obs("2026-10-01", "2026-10-31", 216000.0, 64800.0, 30.0, 500, 230, 4100.0, 1.86, currency="SAR"),
        },
    ]
    raw_json = json.dumps(
        {
            "summary": "Monthly comparison.",
            "insights": [
                "September net revenue was 180,000.00 USD.",  # Currency mismatch
                "October net revenue was 180,000.00 SAR.",    # Period swap (Sep value attributed to Oct)
                "October led with 216,000.00 SAR in net revenue.",  # Valid
            ],
        }
    )

    res = compose_structured_grounded_response(
        raw_final_answer=raw_json,
        user_query="Compare September and October",
        dataset_columns=["date", "product", "quantity", "unit_price", "unit_cost"],
        language="en",
        tool_calls_history=tool_history,
    )

    assert res["verification_status"] == "PARTIAL"
    assert "180,000.00 USD" not in res["final_answer"]
    assert "October net revenue was 180,000.00 SAR" not in res["final_answer"]
    assert "October led with 216,000.00 SAR" in res["final_answer"]


def test_render_all_supported_tools_bilingual_and_truncated_note():
    observations = [
        {
            "currency": "SAR",
            "period_a": {"label": "2026-09", "net_revenue": 1000.0, "net_units": 10, "orders_count": 5},
            "period_b": {"label": "2026-10", "net_revenue": 1250.0, "net_units": 12, "orders_count": 6},
            "variance": {"revenue_delta": 250.0, "revenue_growth_percentage": 25.0, "revenue_growth_status": "positive"},
        },
        {
            "currency": "SAR",
            "dimension": "region",
            "segments": [
                {"name": "Riyadh", "net_orders": 4, "net_units": 8, "net_revenue": 800.0, "gross_profit": 240.0, "gross_margin_percentage": 30.0, "revenue_percentage": 64.0},
                {"name": "Jeddah", "net_orders": 2, "net_units": 4, "net_revenue": 450.0, "gross_profit": 135.0, "gross_margin_percentage": 30.0, "revenue_percentage": 36.0},
            ],
        },
        {
            "currency": "SAR",
            "rankings": [
                {"product": "Espresso Machine", "units": 2, "net_revenue": 700.0, "gross_profit": 210.0, "gross_margin_percentage": 30.0},
            ],
        },
        {
            "currency": "SAR",
            "truncated": True,
            "total_groups": 25,
            "row_count_matched": 25,
            "results": [{"category": "Coffee", "net_revenue": 1250.0}],
        },
        {
            "currency": "SAR",
            "anomalies_count": 1,
            "method_used": "iqr",
        },
    ]

    ar_md = render_grounded_data_blocks(observations, language="ar")
    en_md = render_grounded_data_blocks(observations, language="en")

    for text in (ar_md, en_md):
        assert "2026-09" in text and "2026-10" in text and "25.0%" in text
        assert "Riyadh" in text and "64.0%" in text
        assert "Espresso Machine" in text
        assert "Coffee" in text
        assert "iqr" in text

    assert "مقتطعة" in ar_md
    assert "truncated" in en_md.lower()


def test_legacy_plain_text_compatibility_preserves_verification():
    tool_history = [
        {
            "tool": "summarize_sales",
            "status": "success",
            "observation": _make_sum_obs("2026-10-01", "2026-10-31", 216000.0, 64800.0, 30.0, 500, 230, 4100.0, 1.86),
        },
    ]

    valid_plain = "بلغ صافي إيرادات أكتوبر 216,000.00 SAR بنسبة هامش 30.0%."
    res_ok = compose_structured_grounded_response(
        raw_final_answer=valid_plain,
        user_query="كم إيرادات أكتوبر؟",
        dataset_columns=["date", "product", "quantity", "unit_price", "unit_cost"],
        language="ar",
        tool_calls_history=tool_history,
    )
    assert res_ok["verification_status"] == "VERIFIED"

    invalid_plain = "بلغ صافي إيرادات أكتوبر 999,000.00 SAR."
    res_bad = compose_structured_grounded_response(
        raw_final_answer=invalid_plain,
        user_query="كم إيرادات أكتوبر؟",
        dataset_columns=["date", "product", "quantity", "unit_price", "unit_cost"],
        language="ar",
        tool_calls_history=tool_history,
    )
    assert res_bad["verification_status"] == "PARTIAL"
    assert res_bad["contradictions"]
    assert "999,000.00" not in res_bad["final_answer"]
    assert "216,000.00 SAR" in res_bad["final_answer"]

    # When no tool observations exist, invalid plain text is BLOCKED
    res_no_obs = compose_structured_grounded_response(
        raw_final_answer=invalid_plain,
        user_query="كم إيرادات أكتوبر؟",
        dataset_columns=["date", "product", "quantity", "unit_price", "unit_cost"],
        language="ar",
        tool_calls_history=[],
    )
    assert res_no_obs["verification_status"] == "BLOCKED"


def test_reproduce_task_2f3d066f_analyze_data_multi_month_growth_and_fallback():
    """Reproduces exact task 2f3d066f tool sequence (1 error + 3 analyze_data calls)."""
    tool_history = [
        {
            "turn": 1,
            "tool": "analyze_data",
            "status": "error",
            "observation": {
                "status": "error",
                "error_code": "INVALID_ARGUMENTS",
                "message": "Group column 'month' not present in dataset columns.",
            },
        },
        {
            "turn": 2,
            "tool": "analyze_data",
            "status": "success",
            "observation": {
                "status": "success",
                "dataset_fingerprint": "fp_2f3d066f",
                "currency": "SAR",
                "row_count_matched": 136,
                "total_groups": 1,
                "truncated": False,
                "group_by": [],
                "date_filter": {"start_date": "2026-09-01", "end_date": "2026-09-30"},
                "results": [{"net_revenue": 26755.25, "gross_profit": 12235.25, "net_units": 247.0, "unique_orders": 78, "gross_margin_percentage": 45.73}],
            },
        },
        {
            "turn": 2,
            "tool": "analyze_data",
            "status": "success",
            "observation": {
                "status": "success",
                "dataset_fingerprint": "fp_2f3d066f",
                "currency": "SAR",
                "row_count_matched": 152,
                "total_groups": 1,
                "truncated": False,
                "group_by": [],
                "date_filter": {"start_date": "2026-10-01", "end_date": "2026-10-31"},
                "results": [{"net_revenue": 28515.75, "gross_profit": 12534.75, "net_units": 234.0, "unique_orders": 87, "gross_margin_percentage": 43.96}],
            },
        },
        {
            "turn": 2,
            "tool": "analyze_data",
            "status": "success",
            "observation": {
                "status": "success",
                "dataset_fingerprint": "fp_2f3d066f",
                "currency": "SAR",
                "row_count_matched": 121,
                "total_groups": 1,
                "truncated": False,
                "group_by": [],
                "date_filter": {"start_date": "2026-11-01", "end_date": "2026-11-30"},
                "results": [{"net_revenue": 24660.5, "gross_profit": 10961.5, "net_units": 211.0, "unique_orders": 77, "gross_margin_percentage": 44.45}],
            },
        },
    ]

    # 1. Valid JSON with +6.58% and -13.52% must be VERIFIED
    valid_json = json.dumps(
        {
            "summary": "مقارنة الأداء المالي لسبتمبر وأكتوبر ونوفمبر بالريال السعودي (SAR).",
            "insights": [
                "نمت الإيرادات في أكتوبر مقارنة بسبتمبر بنسبة +6.58% لتصل إلى 28,515.75 SAR.",
                "تراجعت الإيرادات في نوفمبر مقارنة بأكتوبر بنسبة -13.52% لتصل إلى 24,660.50 SAR.",
                "حقق أكتوبر أعلى صافي إيرادات بقيمة 28,515.75 SAR.",
            ],
            "recommendations": ["تحليل أسباب تراجع الطلب في نوفمبر."],
        },
        ensure_ascii=False,
    )
    res_json = compose_structured_grounded_response(
        raw_final_answer=valid_json,
        user_query="قارن الأداء المالي للمتجر خلال سبتمبر وأكتوبر ونوفمبر",
        dataset_columns=["date", "product", "quantity", "unit_price", "unit_cost", "order_id"],
        language="ar",
        tool_calls_history=tool_history,
    )
    assert res_json["verification_status"] == "VERIFIED", res_json["contradictions"]
    for token in ("26,755.25 SAR", "28,515.75 SAR", "24,660.50 SAR", "+6.58%", "-13.52%"):
        assert token in res_json["final_answer"]

    # 2. Legacy plain text with +6.58% and -13.52% also passes VERIFIED and STILL renders full tables
    valid_plain = "نمت الإيرادات في أكتوبر مقارنة بسبتمبر بنسبة +6.58% لتصل إلى 28,515.75 SAR. وتراجعت الإيرادات في نوفمبر مقارنة بأكتوبر بنسبة -13.52% لتصل إلى 24,660.50 SAR."
    res_plain = compose_structured_grounded_response(
        raw_final_answer=valid_plain,
        user_query="قارن الأداء المالي للمتجر خلال سبتمبر وأكتوبر ونوفمبر",
        dataset_columns=["date", "product", "quantity", "unit_price", "unit_cost", "order_id"],
        language="ar",
        tool_calls_history=tool_history,
    )
    assert res_plain["verification_status"] == "VERIFIED", res_plain["contradictions"]
    assert "26,755.25 SAR" in res_plain["final_answer"]
    assert "+6.58%" in res_plain["final_answer"]
    assert "-13.52%" in res_plain["final_answer"]

    # 3. Malformed JSON yields PARTIAL without losing any of the 3 months
    res_malformed = compose_structured_grounded_response(
        raw_final_answer='{"summary": "مقارنة ناقصة',
        user_query="قارن الأداء المالي للمتجر خلال سبتمبر وأكتوبر ونوفمبر",
        dataset_columns=["date", "product", "quantity", "unit_price", "unit_cost", "order_id"],
        language="ar",
        tool_calls_history=tool_history,
    )
    assert res_malformed["verification_status"] == "PARTIAL"
    for token in ("26,755.25 SAR", "28,515.75 SAR", "24,660.50 SAR", "+6.58%", "-13.52%"):
        assert token in res_malformed["final_answer"]

    # 4. _format_verified_summary fallback itself includes all 3 months and consecutive growths
    fallback_txt = _format_verified_summary([tc["observation"] for tc in tool_history if tc["status"] == "success"], "ar")
    for token in ("26,755.25 SAR", "28,515.75 SAR", "24,660.50 SAR", "+6.58%", "-13.52%"):
        assert token in fallback_txt


def test_agent_loop_end_to_end_structured_plain_and_malformed_json(tmp_path):
    """End-to-end AgentLoop verification with mocked Gemini responses (JSON, plain text, malformed JSON, false claim)."""
    csv_path = tmp_path / "sales_sep_oct_nov.csv"
    csv_path.write_text(
        "date,product,quantity,unit_price,unit_cost,order_id,currency\n"
        "2026-09-10,Coffee,10,100,60,O1,SAR\n"
        "2026-10-12,Coffee,12,100,60,O2,SAR\n"
        "2026-11-15,Coffee,9,100,60,O3,SAR\n",
        encoding="utf-8",
    )

    def _mk_fc(name: str, args: dict):
        return SimpleNamespace(name=name, args=args)

    def _mk_resp(text: str = "", function_calls=None):
        return SimpleNamespace(
            text=text,
            function_calls=function_calls or [],
            candidates=[SimpleNamespace(content=SimpleNamespace(role="model", parts=[]))],
            usage_metadata=SimpleNamespace(prompt_token_count=100, candidates_token_count=50),
        )

    def _run_case(sess_id: str, final_model_text: str):
        DatasetManager.register_dataset(session_id=sess_id, csv_path_or_df=str(csv_path), user_id="test_user")
        mem = SQLiteMemoryManager(db_path=tmp_path / f"{sess_id}.db")
        agent = RetailMindAgent(api_key="test-key", execution_transport="direct", memory_manager=mem, max_turns=5)

        calls = [
            _mk_resp(
                function_calls=[
                    _mk_fc("analyze_data", {"session_id": sess_id, "start_date": "2026-09-01", "end_date": "2026-09-30", "aggregations": [{"column": "line_revenue", "func": "sum", "alias": "net_revenue"}]}),
                    _mk_fc("analyze_data", {"session_id": sess_id, "start_date": "2026-10-01", "end_date": "2026-10-31", "aggregations": [{"column": "line_revenue", "func": "sum", "alias": "net_revenue"}]}),
                    _mk_fc("analyze_data", {"session_id": sess_id, "start_date": "2026-11-01", "end_date": "2026-11-30", "aggregations": [{"column": "line_revenue", "func": "sum", "alias": "net_revenue"}]}),
                ]
            ),
            _mk_resp(text=final_model_text),
        ]
        idx = {"i": 0}

        class _FakeModels:
            def generate_content(self, **kwargs):
                r = calls[idx["i"]]
                idx["i"] += 1
                return r

        agent._client = SimpleNamespace(models=_FakeModels())
        try:
            return agent.run_task(
                user_query="قارن بين سبتمبر وأكتوبر ونوفمبر",
                session_id=sess_id,
                user_id="test_user",
                language="ar",
                enable_memory=False,
            )
        finally:
            DatasetManager.clear_session(sess_id)
            mem.close()

    # Case A: Valid structured JSON -> VERIFIED
    res_a = _run_case(
        "sess_loop_json",
        json.dumps(
            {
                "summary": "مقارنة الأشهر الثلاثة بالريال السعودي (SAR).",
                "insights": [
                    "ارتفعت إيرادات أكتوبر بنسبة +20.0% مقارنة بسبتمبر.",
                    "انخفضت إيرادات نوفمبر بنسبة -25.0% مقارنة بأكتوبر.",
                ],
                "recommendations": ["تعزيز مبيعات نوفمبر."],
            },
            ensure_ascii=False,
        ),
    )
    assert res_a.verification_status == "VERIFIED", (res_a.stop_reason, res_a.final_answer)
    for tok in ("1,000.00 SAR", "1,200.00 SAR", "900.00 SAR", "+20.0%", "-25.0%"):
        assert tok in res_a.final_answer

    # Case B: Plain text -> VERIFIED + mandatory deterministic tables still rendered
    res_b = _run_case(
        "sess_loop_plain",
        "نمت الإيرادات في أكتوبر مقارنة بسبتمبر بنسبة +20.0% لتصل إلى 1,200.00 SAR. وتراجعت الإيرادات في نوفمبر مقارنة بأكتوبر بنسبة -25.0% لتصل إلى 900.00 SAR.",
    )
    assert res_b.verification_status == "VERIFIED"
    assert "1,000.00 SAR" in res_b.final_answer
    assert "1,200.00 SAR" in res_b.final_answer
    assert "900.00 SAR" in res_b.final_answer

    # Case C: Malformed JSON -> PARTIAL + deterministic tables preserved
    res_c = _run_case("sess_loop_bad_json", '{"summary": "broken')
    assert res_c.verification_status == "PARTIAL"
    assert "broken" not in res_c.final_answer
    for tok in ("1,000.00 SAR", "1,200.00 SAR", "900.00 SAR", "+20.0%", "-25.0%"):
        assert tok in res_c.final_answer

    # Case D: JSON with false ranking & fabricated number -> PARTIAL, false claims excluded, valid insight kept
    res_d = _run_case(
        "sess_loop_false_claim",
        json.dumps(
            {
                "summary": "ملخص الأداء الشهري.",
                "insights": [
                    "نوفمبر هو أعلى شهر إيرادات.",
                    "بلغت إيرادات سبتمبر 999,999 SAR.",
                    "سجّل أكتوبر أعلى إيرادات بقيمة 1,200.00 SAR.",
                ],
            },
            ensure_ascii=False,
        ),
    )
    assert res_d.verification_status == "PARTIAL"
    assert "999,999" not in res_d.final_answer
    assert "نوفمبر هو أعلى شهر إيرادات" not in res_d.final_answer
    assert "1,200.00 SAR" in res_d.final_answer
    assert "1,000.00 SAR" in res_d.final_answer
    assert "900.00 SAR" in res_d.final_answer


def test_mixed_prose_plus_raw_json_no_duplicate_tables_and_dedup_insights():
    """Mixed prose + model table + raw JSON must strip raw JSON, keep tables once, and deduplicate insights/recs."""
    tool_history = [
        {
            "tool": "summarize_sales",
            "status": "success",
            "observation": _make_sum_obs("2026-09-01", "2026-09-30", 180000.0, 54000.0, 30.0, 420, 190, 3200.0, 1.75),
        },
        {
            "tool": "summarize_sales",
            "status": "success",
            "observation": _make_sum_obs("2026-10-01", "2026-10-31", 216000.0, 64800.0, 30.0, 500, 230, 4100.0, 1.86),
        },
    ]
    mixed_raw = (
        "إليك ملخص الأداء:\n\n"
        "| الشهر | صافي الإيرادات |\n|---|---|\n| سبتمبر | 180,000.00 SAR |\n| أكتوبر | 216,000.00 SAR |\n\n"
        "```json\n"
        + json.dumps(
            {
                "summary": "تحليل الأداء الشهري بالريال السعودي (SAR).",
                "insights": [
                    "ارتفعت المبيعات في أكتوبر مقارنة بسبتمبر بنسبة +20.0%.",
                    "ارتفعت المبيعات في أكتوبر مقارنة بسبتمبر بنسبة +20.0%.",  # duplicate
                ],
                "recommendations": [
                    "الحفاظ على زخم الطلب في أكتوبر.",
                    "الحفاظ على زخم الطلب في أكتوبر.",  # duplicate
                ],
            },
            ensure_ascii=False,
        )
        + "\n```"
    )

    res = compose_structured_grounded_response(
        raw_final_answer=mixed_raw,
        user_query="قارن بين سبتمبر وأكتوبر",
        dataset_columns=["date", "product", "quantity", "unit_price", "unit_cost"],
        language="ar",
        tool_calls_history=tool_history,
    )
    assert res["verification_status"] == "VERIFIED", res["contradictions"]
    assert "```json" not in res["final_answer"]
    assert '"summary"' not in res["final_answer"]
    assert '"insights"' not in res["final_answer"]
    assert res["final_answer"].count("| الفترة |") == 1
    assert res["final_answer"].count("| الفترة الأساسية |") == 1
    assert res["final_answer"].count("ارتفعت المبيعات في أكتوبر") == 1
    assert res["final_answer"].count("الحفاظ على زخم الطلب") == 1


def test_unsupported_causal_claims_blocked_while_data_backed_causes_allowed_bilingual():
    tool_history = [
        {
            "tool": "summarize_sales",
            "status": "success",
            "observation": _make_sum_obs("2026-10-01", "2026-10-31", 216000.0, 64800.0, 30.0, 500, 230, 4100.0, 1.86),
        },
        {
            "tool": "summarize_sales",
            "status": "success",
            "observation": _make_sum_obs("2026-11-01", "2026-11-30", 194400.0, 58320.0, 30.0, 450, 210, 4088.0, 2.06),
        },
    ]

    # Arabic: external causal claim excluded, data-backed cause kept -> PARTIAL
    ar_json = json.dumps(
        {
            "summary": "مقارنة أكتوبر ونوفمبر.",
            "insights": [
                "تراجعت المبيعات في نوفمبر بسبب اشتداد المنافسة وتغير الطقس.",  # unsupported external cause
                "تراجعت الإيرادات في نوفمبر بنسبة -10.0% بسبب انخفاض الوحدات والطلبات.",  # data-backed cause
            ],
        },
        ensure_ascii=False,
    )
    res_ar = compose_structured_grounded_response(
        raw_final_answer=ar_json,
        user_query="قارن أكتوبر ونوفمبر",
        dataset_columns=["date", "product", "quantity", "unit_price", "unit_cost"],
        language="ar",
        tool_calls_history=tool_history,
    )
    assert res_ar["verification_status"] == "PARTIAL"
    assert "المنافسة" not in res_ar["final_answer"]
    assert "انخفاض الوحدات والطلبات" in res_ar["final_answer"]
    assert res_ar["final_answer"].count("| الفترة |") == 1
    assert t("verify_status_partial", "ar")

    # English: external causal claim excluded, data-backed cause kept -> PARTIAL
    en_json = json.dumps(
        {
            "summary": "October vs November comparison.",
            "insights": [
                "November revenue dropped due to holiday weather and competitor discounts.",  # unsupported external cause
                "November revenue dropped -10.0% due to lower units and orders.",  # data-backed cause
            ],
        }
    )
    res_en = compose_structured_grounded_response(
        raw_final_answer=en_json,
        user_query="Compare October and November",
        dataset_columns=["date", "product", "quantity", "unit_price", "unit_cost"],
        language="en",
        tool_calls_history=tool_history,
    )
    assert res_en["verification_status"] == "PARTIAL"
    assert "competitor discounts" not in res_en["final_answer"]
    assert "lower units and orders" in res_en["final_answer"]
    assert res_en["final_answer"].count("| Period |") == 1
    assert t("verify_status_partial", "en")
    assert t("verify_status_verified", "ar") and t("verify_status_verified", "en")


def test_reproduce_b1e75911_dedup_compare_periods_generalization_and_tech_tokens():
    """Reproduces task b1e75911: 3x analyze_data + 2x compare_periods + generalization + unit_cost token."""
    tool_history = [
        {"turn": 1, "tool": "analyze_data", "status": "error", "observation": {"status": "error", "message": "Group column 'month' not present"}},
        {"turn": 2, "tool": "analyze_data", "status": "success", "observation": {"status": "success", "dataset_fingerprint": "fp_b1", "currency": "SAR", "row_count_matched": 136, "total_groups": 1, "truncated": False, "group_by": [], "date_filter": {"start_date": "2026-09-01", "end_date": "2026-09-30"}, "results": [{"net_revenue": 26755.25, "gross_profit": 12235.25, "net_units": 247.0, "unique_orders": 78, "gross_margin_percentage": 45.73}]}},
        {"turn": 2, "tool": "analyze_data", "status": "success", "observation": {"status": "success", "dataset_fingerprint": "fp_b1", "currency": "SAR", "row_count_matched": 152, "total_groups": 1, "truncated": False, "group_by": [], "date_filter": {"start_date": "2026-10-01", "end_date": "2026-10-31"}, "results": [{"net_revenue": 28515.75, "gross_profit": 12534.75, "net_units": 234.0, "unique_orders": 87, "gross_margin_percentage": 43.96}]}},
        {"turn": 2, "tool": "analyze_data", "status": "success", "observation": {"status": "success", "dataset_fingerprint": "fp_b1", "currency": "SAR", "row_count_matched": 121, "total_groups": 1, "truncated": False, "group_by": [], "date_filter": {"start_date": "2026-11-01", "end_date": "2026-11-30"}, "results": [{"net_revenue": 24660.5, "gross_profit": 10961.5, "net_units": 211.0, "unique_orders": 77, "gross_margin_percentage": 44.45}]}},
        {"turn": 2, "tool": "compare_periods", "status": "success", "observation": {"currency": "SAR", "period_a": {"label": "2026-09-01 to 2026-09-30", "net_revenue": 26755.25, "net_units": 247.0, "orders_count": 78}, "period_b": {"label": "2026-10-01 to 2026-10-31", "net_revenue": 28515.75, "net_units": 234.0, "orders_count": 87}, "variance": {"revenue_delta": 1760.5, "revenue_growth_percentage": 6.58, "revenue_growth_status": "positive"}}},
        {"turn": 2, "tool": "compare_periods", "status": "success", "observation": {"currency": "SAR", "period_a": {"label": "2026-10-01 to 2026-10-31", "net_revenue": 28515.75, "net_units": 234.0, "orders_count": 87}, "period_b": {"label": "2026-11-01 to 2026-11-30", "net_revenue": 24660.5, "net_units": 211.0, "orders_count": 77}, "variance": {"revenue_delta": -3855.25, "revenue_growth_percentage": -13.52, "revenue_growth_status": "negative"}}},
    ]
    raw_json = json.dumps(
        {
            "summary": "أظهر المتجر أداءً متفاوتاً، بينما شهد نوفمبر تراجعاً في كافة المؤشرات المالية والتشغيلية.",
            "insights": [
                "حقق شهر أكتوبر أعلى إيرادات (28,515.75 SAR) وأعلى عدد طلبات (87).",
                "نمو الإيرادات بنسبة +6.58% في أكتوبر، وتراجعها بنسبة -13.52% في نوفمبر.",
            ],
            "recommendations": [
                "مراجعة تكاليف الوحدات (unit_cost) لضمان الحفاظ على هوامش ربح مستقرة.",
            ],
        },
        ensure_ascii=False,
    )

    res = compose_structured_grounded_response(
        raw_final_answer=raw_json,
        user_query="قارن الأداء المالي للمتجر خلال سبتمبر وأكتوبر ونوفمبر",
        dataset_columns=["date", "product", "quantity", "unit_price", "unit_cost", "order_id"],
        language="ar",
        tool_calls_history=tool_history,
    )

    # Unsupported all-metrics generalization isolated (margin rose 43.96% -> 44.45%)
    assert res["verification_status"] == "PARTIAL"
    assert "كافة المؤشرات" not in res["final_answer"]
    # Duplicate compare_periods tables omitted; unified tables appear once
    assert res["final_answer"].count("| النطاق والفترة |") == 1
    assert "| الفترة | صافي الإيرادات | الوحدات |" not in res["final_answer"]
    assert res["final_answer"].count("| الفترة الأساسية |") == 1
    # Technical token sanitized
    assert "unit_cost" not in res["final_answer"]
    assert "28,515.75 SAR" in res["final_answer"]


def test_agent_loop_recovery_after_tool_error_sets_verified_not_failed(tmp_path):
    """When Turn 1 tool call errors and Turn 2 recovers, RetailMindAgent must report VERIFIED, not FAILED."""
    csv_path = tmp_path / "sales_rec.csv"
    csv_path.write_text(
        "date,product,quantity,unit_price,unit_cost,order_id,currency\n"
        "2026-09-10,Coffee,10,100,60,O1,SAR\n"
        "2026-10-12,Coffee,12,100,60,O2,SAR\n",
        encoding="utf-8",
    )
    sess_id = "sess_recovery_ux"
    DatasetManager.register_dataset(session_id=sess_id, csv_path_or_df=str(csv_path), user_id="test_user")
    mem = SQLiteMemoryManager(db_path=tmp_path / "rec.db")
    agent = RetailMindAgent(api_key="test-key", execution_transport="direct", memory_manager=mem, max_turns=5)

    def _mk_resp(text: str = "", function_calls=None):
        return SimpleNamespace(
            text=text,
            function_calls=function_calls or [],
            candidates=[SimpleNamespace(content=SimpleNamespace(role="model", parts=[]))],
            usage_metadata=SimpleNamespace(prompt_token_count=100, candidates_token_count=50),
        )

    calls = [
        _mk_resp(function_calls=[SimpleNamespace(name="analyze_data", args={"session_id": sess_id, "group_by": ["month"], "aggregations": [{"column": "line_revenue", "func": "sum", "alias": "net_revenue"}]})]),
        _mk_resp(function_calls=[
            SimpleNamespace(name="summarize_sales", args={"session_id": sess_id, "start_date": "2026-09-01", "end_date": "2026-09-30"}),
            SimpleNamespace(name="summarize_sales", args={"session_id": sess_id, "start_date": "2026-10-01", "end_date": "2026-10-31"}),
        ]),
        _mk_resp(text=json.dumps({
            "summary": "تحليل مقارنة سبتمبر وأكتوبر بالريال السعودي (SAR).",
            "insights": ["ارتفعت إيرادات أكتوبر مقارنة بسبتمبر بنسبة +20.0% لتصل إلى 1,200.00 SAR."],
            "recommendations": [],
        }, ensure_ascii=False)),
    ]
    idx = {"i": 0}

    class _FakeModels:
        def generate_content(self, **kwargs):
            r = calls[idx["i"]]
            idx["i"] += 1
            return r

    agent._client = SimpleNamespace(models=_FakeModels())
    try:
        res = agent.run_task(
            user_query="قارن سبتمبر وأكتوبر",
            session_id=sess_id,
            user_id="test_user",
            language="ar",
            enable_memory=False,
        )
    finally:
        DatasetManager.clear_session(sess_id)
        mem.close()

    assert res.stop_reason == "FINAL_ANSWER"
    assert res.verification_status == "VERIFIED", res.final_answer
    assert res.is_verified is True
    assert "تعذر إكمال التحليل" not in res.final_answer
    assert "1,000.00 SAR" in res.final_answer
    assert "1,200.00 SAR" in res.final_answer
    assert "+20.0%" in res.final_answer


def test_reproduce_f5ebf9dc_composite_filters_and_share_via_agent_loop(tmp_path):
    """Reproduces task f5ebf9dc end-to-end via RetailMindAgent: composite filters + 6.52% share + 0 vs unavailable returns."""
    csv_path = tmp_path / "f5ebf9dc.csv"
    # Build synthetic dataset where Riyadh+Web in Nov = 5212.75 SAR and total = 79931.50 SAR (6.52% share)
    # 21 sales records in Nov Riyadh+Web (zero returns in subset, 1 return in rest of store)
    lines = ["date,product,quantity,unit_price,unit_cost,order_id,الفرع,قناة البيع,currency"]
    for i in range(1, 21):
        lines.append(f"2026-11-{1 + (i % 20):02d},ItemA_{i},1,250.00,150.00,ORD_RW_{i % 12},الرياض,الموقع الإلكتروني,SAR")
    lines.append("2026-11-25,ItemB,1,212.75,112.75,ORD_RW_0,الرياض,الموقع الإلكتروني,SAR")
    # Remaining store revenue = 79931.50 - 5212.75 = 74718.75 (with 1 return row)
    lines.append("2026-10-05,ItemC,10,7500.00,4000.00,ORD_OTHER_1,جدة,المتجر,SAR")
    lines.append("2026-10-06,ItemC,-1,281.25,150.00,ORD_OTHER_2,جدة,المتجر,SAR")
    csv_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    sess_id = "sess_f5ebf9dc_repro"
    DatasetManager.register_dataset(session_id=sess_id, csv_path_or_df=str(csv_path), user_id="test_user")
    mem = SQLiteMemoryManager(db_path=tmp_path / "f5.db")
    agent = RetailMindAgent(api_key="test-key", execution_transport="direct", memory_manager=mem, max_turns=5)

    def _mk_resp(text: str = "", function_calls=None):
        return SimpleNamespace(
            text=text,
            function_calls=function_calls or [],
            candidates=[SimpleNamespace(content=SimpleNamespace(role="model", parts=[]))],
            usage_metadata=SimpleNamespace(prompt_token_count=100, candidates_token_count=50),
        )

    calls = [
        _mk_resp(function_calls=[
            SimpleNamespace(name="analyze_data", args={
                "session_id": sess_id,
                "start_date": "2026-11-01",
                "end_date": "2026-11-30",
                "filters": [
                    {"column": "الفرع", "op": "eq", "value": "الرياض"},
                    {"column": "قناة البيع", "op": "eq", "value": "الموقع الإلكتروني"},
                ],
                "aggregations": [
                    {"column": "line_revenue", "func": "sum", "alias": "net_revenue"},
                    {"column": "line_profit", "func": "sum", "alias": "gross_profit"},
                    {"column": "quantity", "func": "sum", "alias": "net_units"},
                    {"column": "order_id", "func": "distinct_count", "alias": "unique_orders"},
                    {"column": "order_id", "func": "count", "alias": "sales_records"},
                ],
            }),
            SimpleNamespace(name="summarize_sales", args={"session_id": sess_id}),
        ]),
        _mk_resp(text=json.dumps({
            "summary": "تحليل مبيعات فرع الرياض عبر الموقع الإلكتروني في نوفمبر 2026 بالريال السعودي (SAR).",
            "insights": [
                "سجّل فرع الرياض عبر الموقع الإلكتروني في نوفمبر صافي إيرادات 5,212.75 SAR بنسبة مساهمة 6.52%.",
                "بلغ إجمالي إيرادات المتجر لكامل الفترة 79,931.50 SAR، وبلغت المرتجعات في النطاق الفرعي 0 سطر (0.0%).",
            ],
            "recommendations": [],
        }, ensure_ascii=False)),
    ]
    idx = {"i": 0}

    class _FakeModels:
        def generate_content(self, **kwargs):
            r = calls[idx["i"]]
            idx["i"] += 1
            return r

    agent._client = SimpleNamespace(models=_FakeModels())
    try:
        res = agent.run_task(
            user_query="حلل مبيعات فرع الرياض خلال شهر نوفمبر 2026 عبر الموقع الإلكتروني فقط",
            session_id=sess_id,
            user_id="test_user",
            language="ar",
            enable_memory=False,
        )
    finally:
        DatasetManager.clear_session(sess_id)
        mem.close()

    assert res.verification_status == "VERIFIED", res.final_answer
    assert res.is_verified is True
    for expected in ("5,212.75 SAR", "79,931.50 SAR", "6.52%", "21", "0 (0.00 SAR / 0.0%)", "الرياض", "الموقع الإلكتروني"):
        assert expected in res.final_answer


def test_subset_share_edge_cases_zero_negative_mismatched_and_false_share():
    """Tests zero/negative denominator, incompatible filters/currency/fingerprint, missing returns, and wrong share %."""
    # 1. Zero/negative denominator -> share UNDEFINED, no crash
    zero_den_hist = [
        {"tool": "analyze_data", "status": "success", "observation": {"dataset_fingerprint": "fp1", "currency": "SAR", "row_count_matched": 5, "group_by": [], "date_filter": {"start_date": "2026-11-01", "end_date": "2026-11-30"}, "filters": [{"column": "الفرع", "op": "eq", "value": "الرياض"}], "results": [{"net_revenue": 500.0}]}},
        {"tool": "summarize_sales", "status": "success", "observation": {"dataset_fingerprint": "fp1", "currency": "SAR", "date_filter": {"start_date": None, "end_date": None}, "net_revenue": 0.0, "profit_metrics": {"available": False}}},
    ]
    res_zero = compose_structured_grounded_response(
        raw_final_answer=json.dumps({"summary": "تقرير النطاق الفرعي."}, ensure_ascii=False),
        user_query="تحليل",
        dataset_columns=["date", "product", "quantity", "unit_price"],
        language="ar",
        tool_calls_history=zero_den_hist,
    )
    assert "غير معرّفة" in res_zero["final_answer"]
    assert "غير متوفر" in res_zero["final_answer"]  # missing returns_metrics clearly marked unavailable

    # 2. Incompatible filters / different currency / different fingerprint -> NO share table generated
    mismatch_hist = [
        {"tool": "analyze_data", "status": "success", "observation": {"dataset_fingerprint": "fp1", "currency": "SAR", "row_count_matched": 5, "group_by": [], "date_filter": {"start_date": "2026-11-01", "end_date": "2026-11-30"}, "filters": [{"column": "الفرع", "op": "eq", "value": "الرياض"}], "results": [{"net_revenue": 500.0}]}},
        {"tool": "summarize_sales", "status": "success", "observation": {"dataset_fingerprint": "fp2", "currency": "USD", "date_filter": {"start_date": None, "end_date": None}, "net_revenue": 5000.0, "profit_metrics": {"available": False}}},
    ]
    md_mismatch = render_grounded_data_blocks([t["observation"] for t in mismatch_hist], language="en")
    assert "Revenue Share" not in md_mismatch

    # 3. False share percentage (e.g. 15.5% instead of 10.0%) -> isolated as PARTIAL
    valid_hist = [
        {"tool": "analyze_data", "status": "success", "observation": {"dataset_fingerprint": "fp1", "currency": "SAR", "row_count_matched": 5, "group_by": [], "date_filter": {"start_date": "2026-11-01", "end_date": "2026-11-30"}, "filters": [{"column": "الفرع", "op": "eq", "value": "الرياض"}], "results": [{"net_revenue": 500.0}], "returns_metrics": None}},
        {"tool": "summarize_sales", "status": "success", "observation": {"dataset_fingerprint": "fp1", "currency": "SAR", "date_filter": {"start_date": None, "end_date": None}, "net_revenue": 5000.0, "profit_metrics": {"available": False}}},
    ]
    res_bad_share = compose_structured_grounded_response(
        raw_final_answer=json.dumps({
            "summary": "ملخص المبيعات بالريال السعودي (SAR).",
            "insights": ["تبلغ نسبة مساهمة فرع الرياض 15.5% من الإجمالي."],
        }, ensure_ascii=False),
        user_query="مساهمة فرع الرياض",
        dataset_columns=["date", "product", "quantity", "unit_price"],
        language="ar",
        tool_calls_history=valid_hist,
    )
    assert res_bad_share["verification_status"] == "PARTIAL"
    assert "15.5%" not in res_bad_share["final_answer"]
    assert "10.0%" in res_bad_share["final_answer"]
