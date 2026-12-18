"""Tests for General Temporal Analysis & Multi-Tool Grounding (zero Gemini API calls)."""

from pathlib import Path
import pandas as pd

from src.retailmind.audit.logger import AuditLogger
from src.retailmind.data.grounding import evaluate_and_ground_response, extract_grounded_facts
from src.retailmind.data.loader import DatasetManager
from src.retailmind.tools.implementations import summarize_sales
from src.retailmind.tools.schemas import SummarizeSalesInput


def test_multi_month_sep_oct_nov_grounding_and_fallback(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("RETAILMIND_DATA_DIR", str(tmp_path / "rm_data"))
    monkeypatch.setenv("RETAILMIND_LOCAL_DEV_SECRET", "test-secret")
    DatasetManager._sessions.clear()

    csv_p = tmp_path / "multi_month_sar.csv"
    csv_p.write_text(
        "order_id,date,product,quantity,unit_price,unit_cost\n"
        "S1,2026-09-05,P1,10,100 SAR,50 SAR\n"
        "S2,2026-09-15,P2,10,167.5525 SAR,95.1975 SAR\n"
        "O1,2026-10-05,P1,10,150 SAR,80 SAR\n"
        "O2,2026-10-20,P2,10,135.1575 SAR,79.81 SAR\n"
        "N1,2026-11-05,P1,10,120 SAR,65 SAR\n"
        "N2,2026-11-20,P2,10,126.605 SAR,71.99 SAR\n",
        encoding="utf-8",
    )
    sess_id = "sess_3m"
    DatasetManager.register_dataset(sess_id, csv_p, user_id="u_3m")

    # Independent pandas reference calculation per month
    df = DatasetManager.get_dataset(sess_id).valid_df
    df["_m"] = df["date"].str.slice(0, 7)
    ref_rev = {}
    for m_key, g in df.groupby("_m"):
        ref_rev[m_key] = round(float((g["quantity"] * g["unit_price"]).sum()), 2)
    ref_g_sep_oct = round(((ref_rev["2026-10"] - ref_rev["2026-09"]) / ref_rev["2026-09"]) * 100.0, 2)
    ref_g_oct_nov = round(((ref_rev["2026-11"] - ref_rev["2026-10"]) / ref_rev["2026-10"]) * 100.0, 2)
    assert ref_g_sep_oct > 0
    assert ref_g_oct_nov < 0

    obs_sep = summarize_sales(SummarizeSalesInput(session_id=sess_id, start_date="2026-09-01", end_date="2026-09-30"))
    obs_oct = summarize_sales(SummarizeSalesInput(session_id=sess_id, start_date="2026-10-01", end_date="2026-10-31"))
    obs_nov = summarize_sales(SummarizeSalesInput(session_id=sess_id, start_date="2026-11-01", end_date="2026-11-30"))
    for o in (obs_sep, obs_oct, obs_nov):
        o["currency"] = "SAR"
        o["dataset_fingerprint"] = "fp_3m"

    tc_hist = [
        {"tool": "summarize_sales", "status": "success", "observation": obs_sep},
        {"tool": "summarize_sales", "status": "success", "observation": obs_oct},
        {"tool": "summarize_sales", "status": "success", "observation": obs_nov},
    ]
    cols = df.columns.tolist()

    # 1. Valid Arabic response with consecutive monthly growth (positive + negative decrease wording)
    valid_ar = (
        f"- سبتمبر: صافي الإيرادات {obs_sep['net_revenue']:,.2f} SAR، إجمالي الربح {obs_sep['profit_metrics']['gross_profit']:,.2f} SAR، الهامش {obs_sep['profit_metrics']['gross_margin_percentage']}%.\n"
        f"- أكتوبر: صافي الإيرادات {obs_oct['net_revenue']:,.2f} SAR، إجمالي الربح {obs_oct['profit_metrics']['gross_profit']:,.2f} SAR، الهامش {obs_oct['profit_metrics']['gross_margin_percentage']}%.\n"
        f"- نوفمبر: صافي الإيرادات {obs_nov['net_revenue']:,.2f} SAR، إجمالي الربح {obs_nov['profit_metrics']['gross_profit']:,.2f} SAR، الهامش {obs_nov['profit_metrics']['gross_margin_percentage']}%.\n"
        f"- من سبتمبر إلى أكتوبر ارتفعت الإيرادات بنسبة {ref_g_sep_oct}%.\n"
        f"- من أكتوبر إلى نوفمبر انخفضت الإيرادات بنسبة {abs(ref_g_oct_nov)}%."
    )
    res_ok = evaluate_and_ground_response(valid_ar, "قارن سبتمبر وأكتوبر ونوفمبر", cols, "ar", tc_hist, sess_id)
    assert res_ok["verification_status"] == "VERIFIED", res_ok

    # 2. Valid English response with signed negative growth
    valid_en = (
        f"September revenue was {obs_sep['net_revenue']:,.2f} SAR, October was {obs_oct['net_revenue']:,.2f} SAR (+{ref_g_sep_oct}% growth from September to October), "
        f"and November was {obs_nov['net_revenue']:,.2f} SAR ({ref_g_oct_nov}% change from October to November)."
    )
    res_en = evaluate_and_ground_response(valid_en, "Compare Sep, Oct, Nov", cols, "en", tc_hist, sess_id)
    assert res_en["verification_status"] == "VERIFIED", res_en

    # 3. Direction mismatch: "ارتفعت" with negative growth -> BLOCKED
    bad_dir = f"من أكتوبر إلى نوفمبر ارتفعت الإيرادات بنسبة {abs(ref_g_oct_nov)}%."
    res_bad_dir = evaluate_and_ground_response(bad_dir, "قارن أكتوبر ونوفمبر", cols, "ar", tc_hist, sess_id)
    assert res_bad_dir["verification_status"] == "BLOCKED"

    # 4. Swapped growth rates between pairs -> BLOCKED
    swapped_pair = f"من سبتمبر إلى أكتوبر تغيرت الإيرادات بنسبة {ref_g_oct_nov}%."
    res_swap = evaluate_and_ground_response(swapped_pair, "قارن سبتمبر وأكتوبر", cols, "ar", tc_hist, sess_id)
    assert res_swap["verification_status"] == "BLOCKED"

    # 5. Fallback MUST include ALL 3 months (Sep, Oct, Nov) + consecutive growth rates, NOT just November!
    fb = res_swap["final_answer"]
    assert "2026-09-01" in fb and "2026-10-01" in fb and "2026-11-01" in fb
    assert f"{ref_g_sep_oct}%" in fb
    assert f"{ref_g_oct_nov}%" in fb


def test_non_2026_year_inference_quarters_and_incompatible_periods(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("RETAILMIND_DATA_DIR", str(tmp_path / "rm_data"))
    monkeypatch.setenv("RETAILMIND_LOCAL_DEV_SECRET", "test-secret")
    DatasetManager._sessions.clear()

    # Year 2025 dataset (verifies no hardcoded 2026!)
    csv_2025 = tmp_path / "y2025.csv"
    csv_2025.write_text(
        "order_id,date,product,quantity,unit_price\n"
        "A1,2025-01-10,P1,10,100\n"
        "A2,2025-04-10,P1,15,100\n",
        encoding="utf-8",
    )
    sess_25 = "sess_y25"
    DatasetManager.register_dataset(sess_25, csv_2025, user_id="u_25")
    o_q1 = summarize_sales(SummarizeSalesInput(session_id=sess_25, start_date="2025-01-01", end_date="2025-03-31"))
    o_q2 = summarize_sales(SummarizeSalesInput(session_id=sess_25, start_date="2025-04-01", end_date="2025-06-30"))
    o_q1["dataset_fingerprint"] = "fp_25"
    o_q2["dataset_fingerprint"] = "fp_25"

    res_q = evaluate_and_ground_response(
        "Q1 revenue was $1,000.00 and Q2 was $1,500.00, growing 50.0% from Q1 to Q2.",
        "Compare Q1 and Q2",
        ["order_id", "date", "product", "quantity", "unit_price"],
        "en",
        [
            {"tool": "summarize_sales", "status": "success", "observation": o_q1},
            {"tool": "summarize_sales", "status": "success", "observation": o_q2},
        ],
        sess_25,
    )
    assert res_q["verification_status"] == "VERIFIED", res_q

    # Incompatible currencies / fingerprints / truncated observations MUST NOT derive growth
    o_sar = dict(o_q1, currency="SAR", dataset_fingerprint="fp_sar")
    o_usd = dict(o_q2, currency="USD", dataset_fingerprint="fp_usd")
    facts_incompat, _ = extract_grounded_facts([o_sar, o_usd])
    assert not any(f.metric_type == "growth" for f in facts_incompat)

    o_trunc = dict(o_q2, truncated=True)
    facts_trunc, _ = extract_grounded_facts([o_q1, o_trunc])
    assert not any(f.metric_type == "growth" for f in facts_trunc)


def test_grounding_block_writes_safe_audit_event(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("RETAILMIND_DATA_DIR", str(tmp_path / "rm_data"))
    AuditLogger._default_instance = None
    audit = AuditLogger(db_path=tmp_path / "rm_data" / "audit.db")

    audit.log_event(
        task_id="t_grd_01",
        user_id="u_grd",
        session_id="s_grd",
        tool_name="financial_grounding",
        action_type="GROUNDING",
        decision="BLOCKED",
        authorization_outcome="GROUNDING_CHECK_FAILED",
        execution_status="BLOCKED",
        reason_code="FINANCIAL_GROUNDING_BLOCK",
        transport="mcp",
        details={"contradiction_count": 1, "reasons": ["Growth claim 99% does not match observed growth."]},
    )
    events = audit.query_events(user_id="u_grd", limit=5)
    assert len(events) == 1
    assert events[0]["reason_code"] == "FINANCIAL_GROUNDING_BLOCK"
    assert events[0]["action_type"] == "GROUNDING"
