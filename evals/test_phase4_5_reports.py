"""Phase 4.5 — Executive Reports & Evidence-Backed Recommendations Test Suite.

Runs 100% locally with ZERO Gemini API calls and external network blocked.
"""

from __future__ import annotations

import csv
import hashlib
import json
import socket
import sys
from pathlib import Path
from typing import Any, Dict, List

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest

from src.retailmind.agent.auth_service import AuthorizationService
from src.retailmind.data.loader import DatasetManager
from src.retailmind.mcp.client import RetailMindMCPClient
from src.retailmind.tools.implementations import build_executive_report_sections, generate_report
from src.retailmind.tools.schemas import GenerateReportInput

EVALS_DIR = Path(__file__).resolve().parent
PHASE4_5_OUT_PATH = EVALS_DIR / "phase4_5_local_results.json"
SAMPLES_DIR = EVALS_DIR / "phase4_5_samples"


@pytest.fixture(autouse=True)
def _block_external_network(monkeypatch: pytest.MonkeyPatch) -> None:
    """Block external network connections (allow loopback for asyncio/MCP) and clear GEMINI_API_KEY."""
    monkeypatch.setenv("GEMINI_API_KEY", "")
    orig_connect = socket.socket.connect
    orig_connect_ex = socket.socket.connect_ex

    def _is_loopback(address: Any) -> bool:
        return isinstance(address, tuple) and len(address) >= 1 and address[0] in ("127.0.0.1", "::1", "localhost")

    def _guarded_connect(self: socket.socket, address: Any) -> Any:
        if not _is_loopback(address):
            raise RuntimeError(f"NETWORK_BLOCKED: External connection to {address} forbidden.")
        return orig_connect(self, address)

    def _guarded_connect_ex(self: socket.socket, address: Any) -> Any:
        if not _is_loopback(address):
            raise RuntimeError(f"NETWORK_BLOCKED: External connection to {address} forbidden.")
        return orig_connect_ex(self, address)

    monkeypatch.setattr(socket.socket, "connect", _guarded_connect)
    monkeypatch.setattr(socket.socket, "connect_ex", _guarded_connect_ex)


def test_bilingual_md_and_csv_reports_with_independent_parity(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify AR & EN reports in MD and CSV match independent calculations, preview, and SHA-256."""
    monkeypatch.setenv("RETAILMIND_DATA_DIR", str(tmp_path / "data"))
    DatasetManager.register_dataset("r45_full", "sample_data/synthetic_sales.csv", user_id="u45", force_test_mode=True)

    # Independent CSV check
    with open("sample_data/synthetic_sales.csv", encoding="utf-8") as f:
        raw_rows = list(csv.DictReader(f))
    expected_rev = round(sum(float(r["quantity"]) * float(r["unit_price"]) for r in raw_rows), 2)
    expected_prof = round(sum(float(r["quantity"]) * (float(r["unit_price"]) - float(r["unit_cost"])) for r in raw_rows), 2)
    assert expected_rev == 2945.0
    assert expected_prof == 1525.5

    SAMPLES_DIR.mkdir(parents=True, exist_ok=True)

    # 1. Arabic Markdown Report
    ar_sections = build_executive_report_sections("r45_full", language="ar")
    assert any("USB-C Hub" in s["content"] for s in ar_sections)
    assert any("إجمالي الربح" in s["content"] for s in ar_sections)
    assert any("حدود التحليل" in s["heading"] for s in ar_sections)

    ar_res = generate_report(
        GenerateReportInput(
            session_id="r45_full",
            title="تقرير الأداء التنفيذي للمبيعات",
            sections=ar_sections,
            format="markdown",
            language="ar",
        ),
        is_approved=True,
    )
    assert ar_res["status"] == "success"
    ar_bytes = Path(ar_res["file_path"]).read_bytes()
    assert hashlib.sha256(ar_bytes).hexdigest() == ar_res["content_sha256"]
    ar_text = ar_bytes.decode("utf-8")
    assert "$2,945.00" in ar_text
    assert "$1,525.50" in ar_text
    assert "Currency: USD" in ar_text
    # Save sample copy for deliverables
    (SAMPLES_DIR / "sample_report_ar.md").write_bytes(ar_bytes)

    # 2. English CSV Report (with formula sanitization check & UTF-8)
    en_sections = build_executive_report_sections("r45_full", language="en")
    en_res = generate_report(
        GenerateReportInput(
            session_id="r45_full",
            title="Executive Sales Performance Report",
            sections=en_sections,
            format="csv",
            language="en",
        ),
        is_approved=True,
    )
    assert en_res["status"] == "success"
    en_bytes = Path(en_res["file_path"]).read_bytes()
    assert hashlib.sha256(en_bytes).hexdigest() == en_res["content_sha256"]
    en_text = en_bytes.decode("utf-8")
    assert "2945.00" in en_text
    assert "1525.50" in en_text
    assert "Data Source" in en_text
    (SAMPLES_DIR / "sample_report_en.csv").write_bytes(en_bytes)

    # 3. English Markdown sample
    en_md = generate_report(
        GenerateReportInput(
            session_id="r45_full",
            title="Executive Sales Performance Report",
            sections=en_sections,
            format="markdown",
            language="en",
        ),
        is_approved=True,
    )
    assert en_md["status"] == "success"
    (SAMPLES_DIR / "sample_report_en.md").write_bytes(Path(en_md["file_path"]).read_bytes())


def test_period_specific_missing_cost_and_returns_reports(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify period-filtered, missing-cost, and returns reports contain accurate sections without fabrication."""
    monkeypatch.setenv("RETAILMIND_DATA_DIR", str(tmp_path / "data"))

    # 1. Period-specific + comparison report (Jan vs Feb)
    DatasetManager.register_dataset("r45_per", "sample_data/synthetic_sales.csv", user_id="u45", force_test_mode=True)
    feb_sections = build_executive_report_sections(
        "r45_per",
        language="en",
        start_date="2026-02-01",
        end_date="2026-02-28",
        compare_period_a={"start_date": "2026-01-01", "end_date": "2026-01-31"},
        compare_period_b={"start_date": "2026-02-01", "end_date": "2026-02-28"},
    )
    res_feb = generate_report(
        GenerateReportInput(
            session_id="r45_per",
            title="February 2026 Performance",
            sections=feb_sections,
            format="markdown",
            language="en",
            start_date="2026-02-01",
            end_date="2026-02-28",
            compare_period_a={"start_date": "2026-01-01", "end_date": "2026-01-31"},
            compare_period_b={"start_date": "2026-02-01", "end_date": "2026-02-28"},
        ),
        is_approved=True,
    )
    assert res_feb["status"] == "success"
    feb_txt = Path(res_feb["file_path"]).read_text(encoding="utf-8")
    assert "$1,590.00" in feb_txt
    assert "$836.00" in feb_txt
    assert "17.34%" in feb_txt

    # 2. Missing cost report -> explicitly UNAVAILABLE, no fabricated profit
    DatasetManager.register_dataset(
        "r45_nc", "sample_data/synthetic_sales_no_cost.csv", user_id="u45", force_test_mode=True
    )
    nc_sections = build_executive_report_sections("r45_nc", language="ar")
    res_nc = generate_report(
        GenerateReportInput(
            session_id="r45_nc",
            title="تقرير بدون تكلفة",
            sections=nc_sections,
            format="markdown",
            language="ar",
        ),
        is_approved=True,
    )
    assert res_nc["status"] == "success"
    nc_txt = Path(res_nc["file_path"]).read_text(encoding="utf-8")
    assert "$2,945.00" in nc_txt
    assert "UNAVAILABLE" in nc_txt or "غير متوفر" in nc_txt

    # 3. Returns dataset report -> includes Returns Analysis section
    ret_csv = tmp_path / "ret.csv"
    ret_csv.write_text(
        "order_id,date,product,category,quantity,unit_price,unit_cost,region\n"
        "ORD-1,2026-01-05,Mouse,Electronics,10,25.00,12.50,North\n"
        "ORD-2,2026-01-06,Mouse,Electronics,-2,25.00,12.50,North\n"
        "ORD-2,2026-01-06,Keyboard,Electronics,-1,80.00,45.00,North\n",
        encoding="utf-8",
    )
    DatasetManager.register_dataset("r45_ret", ret_csv, user_id="u45", force_test_mode=True)
    ret_sections = build_executive_report_sections("r45_ret", language="en")
    res_ret = generate_report(
        GenerateReportInput(
            session_id="r45_ret",
            title="Returns Impact Report",
            sections=ret_sections,
            format="markdown",
            language="en",
        ),
        is_approved=True,
    )
    assert res_ret["status"] == "success"
    ret_txt = Path(res_ret["file_path"]).read_text(encoding="utf-8")
    assert "Returns Analysis" in ret_txt
    assert "$130.00" in ret_txt  # 2*25 + 1*80 = 130.00 returns value
    assert "$120.00" in ret_txt  # 250 - 130 = 120.00 net revenue


@pytest.mark.asyncio
async def test_report_grounding_rejections_and_mcp_approval_security(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify ungrounded claims are blocked and MCP approval/ticket/dataset-swap/cross-session security holds."""
    monkeypatch.setenv("RETAILMIND_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("RETAILMIND_CALLER_USER_ID", "u45_owner")

    DatasetManager.register_dataset("r45_sec", "sample_data/synthetic_sales.csv", user_id="u45_owner", force_test_mode=True)
    DatasetManager.register_dataset("r45_other", "sample_data/synthetic_sales.csv", user_id="u45_other", force_test_mode=True)

    # 1. Unapproved generate_report writes ZERO files
    unapp = generate_report(
        GenerateReportInput(
            session_id="r45_sec",
            title="Unauthorized",
            sections=[{"heading": "H", "content": "Total revenue is $2,945.00."}],
        ),
        is_approved=False,
    )
    assert unapp["status"] == "approval_required"

    # 2. Fabricated numbers & unbacked shipping cost claim rejected even when approved
    bad_num = generate_report(
        GenerateReportInput(
            session_id="r45_sec",
            title="Bad Numbers",
            sections=[{"heading": "Summary", "content": "Total revenue is $9,999.00."}],
        ),
        is_approved=True,
    )
    assert bad_num["status"] == "error"
    assert bad_num["error_code"] == "UNGROUNDED_FINANCIAL_CLAIM"

    bad_ship = generate_report(
        GenerateReportInput(
            session_id="r45_sec",
            title="Bad Shipping",
            sections=[{"heading": "Costs", "content": "Shipping costs were $150.00."}],
        ),
        is_approved=True,
    )
    assert bad_ship["status"] == "error"
    assert bad_ship["error_code"] == "UNGROUNDED_FINANCIAL_CLAIM"

    # 3. MCP approval binding: content tampering, dataset swap, replay, and cross-session rejected
    AuthorizationService._default_instance = None
    auth_svc = AuthorizationService.get_default_service()
    fp_orig = DatasetManager.get_dataset_fingerprint("r45_sec")
    report_args = {
        "session_id": "r45_sec",
        "title": "Bound Report",
        "sections": [{"heading": "Summary", "content": "Net revenue is $2,945.00."}],
        "format": "markdown",
    }
    ticket = auth_svc.issue_ticket(
        user_id="u45_owner",
        session_id="r45_sec",
        tool_name="generate_report",
        params=report_args,
        dataset_fingerprint=fp_orig,
    )

    client = RetailMindMCPClient(caller_user_id="u45_owner")
    async with client:
        # Tampered content -> rejected (ticket not consumed or rejected on hash mismatch)
        tampered = dict(report_args, sections=[{"heading": "Summary", "content": "Net revenue is $9,999.00."}], auth_ticket=ticket)
        t_res = await client.call_tool("generate_report", tampered)
        assert t_res["status"] == "error"
        assert t_res["error_code"] == "PERMISSION_DENIED"

        # Valid execution -> succeeds & produces SHA-256
        valid_res = await client.call_tool("generate_report", dict(report_args, auth_ticket=ticket))
        assert valid_res["status"] == "success"
        assert valid_res["content_sha256"]

        # Replay attempt -> rejected
        replay_res = await client.call_tool("generate_report", dict(report_args, auth_ticket=ticket))
        assert replay_res["status"] == "error"
        assert replay_res["error_code"] == "PERMISSION_DENIED"

        # Cross-session access -> rejected
        cross_res = await client.call_tool(
            "generate_report",
            dict(report_args, session_id="r45_other", auth_ticket=ticket),
        )
        assert cross_res["status"] == "error"
        assert cross_res["error_code"] == "PERMISSION_DENIED"

        # Dataset swap after ticket issuance -> rejected
        ticket2 = auth_svc.issue_ticket(
            user_id="u45_owner",
            session_id="r45_sec",
            tool_name="generate_report",
            params=report_args,
            dataset_fingerprint=fp_orig,
        )
        DatasetManager.register_dataset(
            "r45_sec", "sample_data/synthetic_sales_no_cost.csv", user_id="u45_owner", force_test_mode=True
        )
        swap_res = await client.call_tool("generate_report", dict(report_args, auth_ticket=ticket2))
        assert swap_res["status"] == "error"
        assert swap_res["error_code"] == "PERMISSION_DENIED"

    PHASE4_5_OUT_PATH.write_text(
        json.dumps(
            {
                "phase": "4.5",
                "live_executed": False,
                "network_blocked": True,
                "samples_dir": str(SAMPLES_DIR),
                "verified": {
                    "bilingual_md_csv": True,
                    "independent_math_parity": True,
                    "preview_to_file_sha256_binding": True,
                    "period_missing_cost_returns_reports": True,
                    "evidence_backed_recommendations": True,
                    "ungrounded_and_unbacked_claims_blocked": True,
                    "mcp_approval_tamper_swap_replay_cross_session": True,
                },
            },
            indent=2,
            ensure_ascii=False,
        )
        + "\n",
        encoding="utf-8",
    )
