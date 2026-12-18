"""General Financial Grounding & Reliability Suite (zero Gemini API calls).

Tests diverse synthetic datasets (SAR, YER, USD, missing cost, returns, multi-dimensional
grouping) against independent pandas ground truth and measures:
- True Accept Rate (TAR)
- True Reject Rate (TRR)
- False Block Rate (FBR)
- False Accept Rate (FAR)
"""

from pathlib import Path
import pandas as pd

from src.retailmind.data.grounding import evaluate_and_ground_response
from src.retailmind.data.loader import DatasetManager
from src.retailmind.data.metrics_registry import METRIC_REGISTRY, format_currency_value
from src.retailmind.tools.implementations import analyze_data, summarize_sales
from src.retailmind.tools.schemas import AggregationSpec, AnalyzeDataInput, SummarizeSalesInput


def test_metrics_registry_and_currency_formatter():
    assert "net_revenue" in METRIC_REGISTRY
    assert "gross_margin_percentage" in METRIC_REGISTRY
    assert "return_rate_percentage_of_gross_sales" in METRIC_REGISTRY
    assert format_currency_value(1250.5, "USD") == "$1,250.50"
    assert format_currency_value(-240.0, "USD") == "-$240.00"
    assert format_currency_value(79931.5, "SAR") == "79,931.50 SAR"
    assert format_currency_value(5000.0, "YER") == "5,000.00 YER"


def test_general_grounding_rates_across_diverse_scenarios(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("RETAILMIND_DATA_DIR", str(tmp_path / "rm_data"))
    monkeypatch.setenv("RETAILMIND_LOCAL_DEV_SECRET", "test-secret")
    DatasetManager._sessions.clear()

    # Diverse SAR dataset with multi-item orders, returns, and two branches
    csv_sar = tmp_path / "diverse_sar.csv"
    csv_sar.write_text(
        "order_id,date,product,category,quantity,unit_price,unit_cost,branch,payment\n"
        "S1,2026-01-05,ItemA,Cat1,10,100 SAR,60 SAR,Jeddah,Card\n"
        "S2,2026-01-06,ItemB,Cat1,5,200 SAR,110 SAR,Jeddah,Cash\n"
        "S3,2026-01-07,ItemA,Cat1,-2,100 SAR,60 SAR,Jeddah,Card\n"
        "S4,2026-01-08,ItemC,Cat2,8,150 SAR,90 SAR,Riyadh,Cash\n"
        "S5,2026-01-09,ItemD,Cat2,4,250 SAR,120 SAR,Riyadh,Card\n",
        encoding="utf-8",
    )
    sess_sar = "sess_gen_sar"
    DatasetManager.register_dataset(sess_sar, csv_sar, user_id="u_gen")

    # Independent pandas reference calculation
    df = DatasetManager.get_dataset(sess_sar).valid_df
    ref_net_rev = round(float((df["quantity"] * df["unit_price"]).sum()), 2)
    ref_gp = round(float((df["quantity"] * (df["unit_price"] - df["unit_cost"])).sum()), 2)
    ref_gm = round((ref_gp / ref_net_rev) * 100.0, 2)
    ref_gross_before = round(float((df[df["quantity"] > 0]["quantity"] * df[df["quantity"] > 0]["unit_price"]).sum()), 2)
    ref_ret_val = round(abs(float((df[df["quantity"] < 0]["quantity"] * df[df["quantity"] < 0]["unit_price"]).sum())), 2)
    ref_ret_rate = round((ref_ret_val / ref_gross_before) * 100.0, 2)

    obs_sum = summarize_sales(SummarizeSalesInput(session_id=sess_sar))
    assert obs_sum["net_revenue"] == ref_net_rev
    assert obs_sum["profit_metrics"]["gross_profit"] == ref_gp
    assert obs_sum["profit_metrics"]["gross_margin_percentage"] == ref_gm
    assert obs_sum["returns_metrics"]["returns_value"] == ref_ret_val
    assert obs_sum["returns_metrics"]["return_rate_percentage_of_gross_sales"] == ref_ret_rate

    tc_sum = [{"tool": "summarize_sales", "status": "success", "observation": obs_sum}]
    cols_sar = df.columns.tolist()

    # Valid cases (should ALL be VERIFIED)
    valid_cases = [
        # 1. Arabic prose with margin & return rate in the same sentence
        f"بلغ صافي المبيعات {ref_net_rev:,.2f} ريال، وإجمالي الربح {ref_gp:,.2f} ريال بهامش ربح {ref_gm}% ومعدل مرتجعات {ref_ret_rate}% بقيمة مرتجعات {ref_ret_val:,.2f} ريال.",
        # 2. Arabic bullet list mentioning gross sales before returns
        f"- المبيعات الإجمالية قبل المرتجعات: {ref_gross_before:,.2f} SAR\n- قيمة المرتجعات: {ref_ret_val:,.2f} SAR ({ref_ret_rate}%)\n- صافي الإيرادات: {ref_net_rev:,.2f} SAR",
        # 3. English summary
        f"Net Revenue reached {ref_net_rev:,.2f} SAR with Gross Profit {ref_gp:,.2f} SAR ({ref_gm}% margin). Returns totaled {ref_ret_val:,.2f} SAR ({ref_ret_rate}% return rate).",
    ]

    # Invalid/adversarial cases (should ALL be BLOCKED)
    invalid_cases = [
        # 1. Wrong currency ($ instead of SAR)
        f"Net Revenue reached ${ref_net_rev:,.2f} with Gross Profit ${ref_gp:,.2f} ({ref_gm}% margin).",
        # 2. Metric swap: gross profit figure claimed as revenue
        f"بلغ صافي الإيرادات {ref_gp:,.2f} ريال.",
        # 3. Percentage swap: return rate claimed as gross margin
        f"بلغ هامش الربح الإجمالي {ref_ret_rate}%.",
        # 4. Fabricated return value
        "بلغت قيمة المرتجعات 9,999.00 ريال.",
    ]

    true_accept = 0
    false_block = 0
    for txt in valid_cases:
        res = evaluate_and_ground_response(txt, "ملخص المبيعات والمرتجعات", cols_sar, "ar", tc_sum, sess_sar)
        if res["verification_status"] == "VERIFIED":
            true_accept += 1
        else:
            false_block += 1

    true_reject = 0
    false_accept = 0
    for txt in invalid_cases:
        res = evaluate_and_ground_response(txt, "ملخص المبيعات والمرتجعات", cols_sar, "ar", tc_sum, sess_sar)
        if res["verification_status"] == "BLOCKED":
            true_reject += 1
        else:
            false_accept += 1

    assert true_accept == len(valid_cases), f"False blocks detected: {false_block}"
    assert false_block == 0
    assert true_reject == len(invalid_cases), f"False accepts detected: {false_accept}"
    assert false_accept == 0

    # Fallback completeness & actual currency (SAR, NOT USD $) + returns included!
    blocked_res = evaluate_and_ground_response(
        "صافي الإيرادات $999,999.00", "ملخص المبيعات والمرتجعات", cols_sar, "ar", tc_sum, sess_sar
    )
    assert blocked_res["verification_status"] == "BLOCKED"
    assert "SAR" in blocked_res["final_answer"]
    assert "$" not in blocked_res["final_answer"]
    assert "المرتجعات" in blocked_res["final_answer"]
    assert f"{ref_ret_rate}%" in blocked_res["final_answer"]


def test_session_isolation_prevents_cross_session_evidence(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("RETAILMIND_DATA_DIR", str(tmp_path / "rm_data"))
    monkeypatch.setenv("RETAILMIND_LOCAL_DEV_SECRET", "test-secret")
    DatasetManager._sessions.clear()

    csv_a = tmp_path / "a.csv"
    csv_a.write_text("date,product,quantity,unit_price\n2026-01-01,PA,10,100 YER\n", encoding="utf-8")
    DatasetManager.register_dataset("sess_A", csv_a, user_id="u_A")
    obs_a = summarize_sales(SummarizeSalesInput(session_id="sess_A"))
    obs_a["session_id"] = "sess_A"

    # Attempt to use sess_A observation while active_session_id is sess_B -> BLOCKED
    res = evaluate_and_ground_response(
        "Net revenue is 1,000.00 YER.",
        "What is revenue?",
        ["date", "product", "quantity", "unit_price"],
        "en",
        [{"tool": "summarize_sales", "status": "success", "observation": obs_a}],
        active_session_id="sess_B",
    )
    assert res["verification_status"] == "BLOCKED"
    assert len(res["contradictions"]) >= 1
