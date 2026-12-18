"""Permanent regression tests for Phase 3.9 UI audit, theming, i18n, and data/safety invariants."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pandas as pd
import pytest
from streamlit.testing.v1 import AppTest

from src.retailmind.config import settings
from src.retailmind.data.loader import DatasetManager
from src.retailmind.memory.manager import SQLiteMemoryManager
from src.retailmind.tools.implementations import generate_report, summarize_sales
from src.retailmind.tools.schemas import GenerateReportInput, SummarizeSalesInput
from src.retailmind.ui.i18n import get_layout_css

APP_PATH = str(Path(__file__).resolve().parent.parent / "app.py")


def test_layout_css_light_dark_and_auto_themes() -> None:
    """Verify Light, Dark, and Auto (prefers-color-scheme) CSS rules are generated cleanly."""
    light_css = get_layout_css("ar", "light")
    dark_css = get_layout_css("en", "dark")
    auto_css = get_layout_css("ar", "auto")

    assert "direction: rtl" in light_css
    assert "#0B1915" not in light_css
    assert "@media (prefers-color-scheme: dark)" not in light_css

    assert "direction: ltr" in dark_css
    assert "#0B1915" in dark_css

    assert "@media (prefers-color-scheme: dark)" in auto_css
    assert "#0B1915" in auto_css


def test_app_language_toggle_preserves_active_view_and_period() -> None:
    """Verify AR -> EN -> AR preserves current_view_key and overview_selected_period."""
    at = AppTest.from_file(APP_PATH, default_timeout=20)
    at.run()
    assert not at.exception
    assert at.session_state["current_view_key"] in ("welcome", "overview")

    # Navigate to Overview with a specific period
    at.session_state["current_view_key"] = "overview"
    at.session_state["overview_selected_period"] = "2026-01"
    at.run()
    assert not at.exception
    assert at.session_state["current_view_key"] == "overview"
    assert at.session_state["overview_selected_period"] == "2026-01"

    # Switch language AR -> EN
    at.session_state["language"] = "en"
    at.run()
    assert not at.exception
    assert at.session_state["language"] == "en"
    assert at.session_state["current_view_key"] == "overview"
    assert at.session_state["overview_selected_period"] == "2026-01"

    # Switch language EN -> AR
    at.session_state["language"] = "ar"
    at.run()
    assert not at.exception
    assert at.session_state["language"] == "ar"
    assert at.session_state["current_view_key"] == "overview"
    assert at.session_state["overview_selected_period"] == "2026-01"


def test_dataset_upload_policies_and_partial_missing_cost(tmp_path: Path) -> None:
    """Verify Public Demo rejection, Trusted Local validation, and partial missing unit_cost."""
    csv_path = tmp_path / "partial_cost.csv"
    csv_path.write_text(
        "date,product,quantity,unit_price,unit_cost\n"
        "2026-01-10,Laptop,2,1000,700\n"
        "2026-01-11,Mouse,5,25,\n",
        encoding="utf-8",
    )

    # Public Demo must reject custom CSV uploads
    with pytest.raises(ValueError, match="UNAUTHENTICATED_DEMO_RESTRICTION"):
        DatasetManager.register_dataset(
            "audit-demo-sess",
            csv_path,
            user_id="public_demo",
            auth_token="",
            force_test_mode=False,
        )

    # Trusted Local must reject CSVs missing required columns
    bad_df = pd.DataFrame({"date": ["2026-01-10"], "product": ["Laptop"]})
    with pytest.raises(ValueError, match="missing required columns"):
        DatasetManager.register_dataset(
            "audit-bad-cols",
            bad_df,
            user_id="local_user",
            auth_token="trusted_local_token",
            force_test_mode=True,
        )

    # Trusted Local accepts valid CSV; partial missing unit_cost sets has_cost_data=False
    ds = DatasetManager.register_dataset(
        "audit-partial-cost",
        csv_path,
        user_id="local_user",
        auth_token="trusted_local_token",
        force_test_mode=True,
    )
    assert len(ds.valid_df) == 2
    assert ds.has_cost_data is False


def test_report_approval_gate_and_grounded_exports(tmp_path: Path) -> None:
    """Verify report generation requires approval and grounds MD/CSV numbers in active data."""
    csv_path = tmp_path / "grounded_sales.csv"
    csv_path.write_text(
        "date,product,quantity,unit_price,unit_cost,category,region,order_id\n"
        "2026-02-01,Espresso Machine,2,1200.00,750.00,Appliances,Riyadh,ORD-1\n"
        "2026-02-02,Coffee Grinder,3,181.6667,100.00,Appliances,Jeddah,ORD-2\n"
        "2026-02-03,Filter Pack,10,0.00,0.00,Accessories,Riyadh,ORD-3\n",
        encoding="utf-8",
    )
    sess_id = "audit-report-sess"
    DatasetManager.register_dataset(
        sess_id,
        csv_path,
        user_id="local_user",
        auth_token="trusted_local_token",
        force_test_mode=True,
    )

    summary = summarize_sales(SummarizeSalesInput(session_id=sess_id))
    net_rev = float(summary["net_revenue"])
    gross_profit = float(summary["profit_metrics"]["gross_profit"])
    assert net_rev == pytest.approx(2945.0, abs=0.01)
    assert gross_profit == pytest.approx(1145.0, abs=0.01)

    req = GenerateReportInput(
        session_id=sess_id,
        title="Audit Grounded Report",
        format="markdown",
        sections=[
            {
                "heading": "Executive Summary",
                "content": f"Net Revenue: ${net_rev:,.2f} | Gross Profit: ${gross_profit:,.2f}",
            }
        ],
    )

    reports_out = tmp_path / "reports"
    reports_out.mkdir()
    with patch(
        "src.retailmind.tools.implementations.settings",
        SimpleNamespace(reports_dir=reports_out, workspace_root=tmp_path),
    ):
        unapproved = generate_report(req, is_approved=False)
        assert unapproved["status"] == "approval_required"
        assert list(reports_out.iterdir()) == []

        approved_md = generate_report(req, is_approved=True)
        assert approved_md["status"] == "success"
        md_path = tmp_path / approved_md["file_path"] if not Path(approved_md["file_path"]).is_absolute() else Path(approved_md["file_path"])
        md_text = md_path.read_text(encoding="utf-8")
        assert "$2,945.00" in md_text
        assert "$1,145.00" in md_text

        req_csv = GenerateReportInput(
            session_id=sess_id,
            title="Audit Grounded CSV",
            format="csv",
            sections=[
                {
                    "heading": "KPI",
                    "content": f"Revenue=${net_rev:,.2f}; Profit=${gross_profit:,.2f}",
                }
            ],
        )
        approved_csv = generate_report(req_csv, is_approved=True)
        assert approved_csv["status"] == "success"
        csv_out_path = tmp_path / approved_csv["file_path"] if not Path(approved_csv["file_path"]).is_absolute() else Path(approved_csv["file_path"])
        csv_text = csv_out_path.read_text(encoding="utf-8")
        assert "$2,945.00" in csv_text
        assert "$1,145.00" in csv_text


def test_sqlite_memory_populated_search_and_user_isolation(tmp_path: Path) -> None:
    """Verify SQLiteMemoryManager retrieves matching records and isolates users/sessions."""
    db_path = tmp_path / "audit_memory.db"
    mem = SQLiteMemoryManager(db_path=str(db_path))

    mem.record_task_memory(
        user_id="merchant_a",
        session_id="sess_a",
        task_id="task_a1",
        query="What were top products in Q1?",
        dataset_fingerprint="fp_store_a",
        summary="Top product: Espresso Machine ($2,400.00).",
        task_status="SUCCESS",
        is_verified=True,
    )
    mem.record_task_memory(
        user_id="merchant_b",
        session_id="sess_b",
        task_id="task_b1",
        query="Secret merchant B revenue",
        dataset_fingerprint="fp_store_b",
        summary="Confidential Merchant B total: $99,999.00.",
        task_status="SUCCESS",
        is_verified=True,
    )

    ctx_a = mem.retrieve_relevant_context("merchant_a", "fp_store_a", limit=5)
    assert len(ctx_a) == 1
    assert "Espresso Machine" in ctx_a[0]["summary"]
    assert all("Merchant B" not in m["summary"] for m in ctx_a)

    ctx_cross = mem.retrieve_relevant_context("merchant_a", "fp_store_b", limit=5)
    assert ctx_cross == []
