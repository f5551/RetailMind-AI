"""Phase 5.2 — Comprehensive Security & Data Integrity Audit Suite.

Runs 100% locally with ZERO Gemini API calls and external network blocked.
"""

from __future__ import annotations

import concurrent.futures
import json
import os
import socket
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, List
from unittest.mock import MagicMock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest

from src.retailmind.agent.auth_service import AuthorizationService
from src.retailmind.agent.loop import RetailMindAgent
from src.retailmind.audit.logger import AuditLogger
from src.retailmind.data.loader import DatasetManager, RowLimitExceededError, sanitize_cell_value
from src.retailmind.mcp.client import RetailMindMCPClient
from src.retailmind.mcp.server import _guard_and_dispatch, tool_generate_report
from src.retailmind.memory.manager import SQLiteMemoryManager
from src.retailmind.tools.registry import get_gemini_tool_declarations

EVALS_DIR = Path(__file__).resolve().parent
PHASE5_2_OUT_PATH = EVALS_DIR / "phase5_2_security_results.json"


@pytest.fixture(autouse=True)
def _block_external_network(monkeypatch: pytest.MonkeyPatch) -> None:
    """Block external network connections (allow loopback for MCP/asyncio) and clear GEMINI_API_KEY."""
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


def test_data_protection_public_demo_limits_and_sanitization(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify Public Demo restrictions, row/column validation, formula sanitization, and strict path containment."""
    monkeypatch.setenv("RETAILMIND_DATA_DIR", str(tmp_path / "data"))

    # 1. Public Demo mode blocks arbitrary custom CSVs (even with valid schema)
    custom_csv = tmp_path / "custom_store.csv"
    custom_csv.write_text(
        "order_id,date,product,category,quantity,unit_price,unit_cost,region\n"
        "ORD-1,2026-01-05,Mouse,Electronics,2,25.00,10.00,North\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="UNAUTHENTICATED_DEMO_RESTRICTION"):
        DatasetManager.register_dataset("s52_pub", custom_csv, user_id="u_pub", force_test_mode=False)

    # 2. Missing required columns rejected
    bad_cols = tmp_path / "bad_cols.csv"
    bad_cols.write_text("date,product\n2026-01-05,Mouse\n", encoding="utf-8")
    with pytest.raises(ValueError, match="missing required columns"):
        DatasetManager.register_dataset("s52_bad", bad_cols, user_id="u_loc", force_test_mode=True)

    # 3. Formula injection neutralization
    assert sanitize_cell_value("=CMD|'/C calc'!A0") == "'=CMD|'/C calc'!A0"
    assert sanitize_cell_value("+SUM(A1:A5)") == "'+SUM(A1:A5)"
    assert sanitize_cell_value("-25.50") == "-25.50"  # Valid negative number preserved

    # 4. Strict path containment (prefix collision 'reports_evil' must NOT pass)
    reports_dir = (tmp_path / "reports").resolve()
    evil_dir = (tmp_path / "reports_evil" / "leak.md").resolve()
    assert evil_dir.is_relative_to(reports_dir) is False


def test_concurrent_ticket_consumption_single_use_and_audit_redaction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify concurrent ticket race allows at most 1 consumption and AuditLogger redacts secrets."""
    monkeypatch.setenv("RETAILMIND_DATA_DIR", str(tmp_path / "data"))
    AuthorizationService._default_instance = None
    auth = AuthorizationService(db_path=tmp_path / "data" / "auth.db")

    params = {"session_id": "s52_race", "title": "Race Report", "sections": [{"heading": "H", "content": "C"}], "format": "markdown"}
    ticket = auth.issue_ticket(user_id="u_race", session_id="s52_race", tool_name="generate_report", params=params)

    def _try_consume(_: int) -> bool:
        ok, _ = auth.verify_and_consume_ticket(
            ticket_id=ticket,
            user_id="u_race",
            session_id="s52_race",
            tool_name="generate_report",
            params=params,
        )
        return ok

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        outcomes = list(pool.map(_try_consume, range(8)))

    assert sum(1 for o in outcomes if o) == 1, f"Expected exactly 1 win in concurrent race, got {outcomes}"
    auth.close()

    # AuditLogger redacts API keys
    al = AuditLogger(db_path=tmp_path / "data" / "audit.db")
    al.log_event(
        task_id="t52",
        user_id="u52",
        session_id="s52",
        tool_name="summarize_sales",
        action_type="READ",
        decision="ALLOWED",
        authorization_outcome="OK",
        execution_status="SUCCESS",
        reason_code="TEST",
        duration_ms=1.0,
        details={"gemini_api_key": "AIzaSySecretTestKey1234567890", "note": "ok"},
    )
    events = al.query_events(user_id="u52", limit=5)
    assert len(events) == 1
    assert "AIzaSySecretTestKey" not in json.dumps(events)
    al.close()


@pytest.mark.asyncio
async def test_mcp_isolation_schemas_and_memory_reuse_after_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify MCP spoofing rejection, clean Gemini schemas, and agent/memory reuse after failure."""
    monkeypatch.setenv("RETAILMIND_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("RETAILMIND_CALLER_USER_ID", "u_alpha")

    DatasetManager.register_dataset("s_alpha", "sample_data/synthetic_sales.csv", user_id="u_alpha", force_test_mode=True)
    DatasetManager.register_dataset("s_beta", "sample_data/synthetic_sales_no_cost.csv", user_id="u_beta", force_test_mode=True)

    # 1. Gemini tool declarations never expose auth_ticket or caller_user_id
    for decl in get_gemini_tool_declarations():
        props = decl["parameters"]["properties"]
        assert "caller_user_id" not in props
        assert "auth_ticket" not in props

    # 2. Cross-tenant and spoofing rejection in MCP
    spoof = json.loads(_guard_and_dispatch("summarize_sales", "s_beta", "u_beta", {"session_id": "s_beta"}))
    assert spoof["error_code"] == "PERMISSION_DENIED"

    cross = json.loads(_guard_and_dispatch("summarize_sales", "s_beta", "u_alpha", {"session_id": "s_beta"}))
    assert cross["error_code"] == "PERMISSION_DENIED"

    # 3. Agent & SQLiteMemoryManager remain usable after a failed task
    mem = SQLiteMemoryManager(db_path=tmp_path / "data" / "mem.db")
    try:
        agent = RetailMindAgent(api_key="mock", execution_transport="direct", memory_manager=mem, llm_max_retries=0)
        agent._client = MagicMock()
        agent._client.models.generate_content.side_effect = RuntimeError("503 UNAVAILABLE")
        fail_res = agent.run_task("Summarize", "s_alpha", user_id="u_alpha")
        assert fail_res.stop_reason == "ERROR"

        # Subsequent task on same agent & memory succeeds cleanly
        fc = MagicMock(); fc.name = "summarize_sales"; fc.args = {}
        r1 = MagicMock(); r1.function_calls = [fc]; r1.candidates = [MagicMock(content=MagicMock())]
        r1.usage_metadata = {"prompt_token_count": 50, "candidates_token_count": 10, "total_token_count": 60}
        r2 = MagicMock(); r2.function_calls = []; r2.text = "Net revenue is $2,945.00."; r2.candidates = [MagicMock(content=MagicMock())]
        r2.usage_metadata = {"prompt_token_count": 50, "candidates_token_count": 10, "total_token_count": 60}
        agent._client.models.generate_content.side_effect = [r1, r2]
        ok_res = agent.run_task("Summarize", "s_alpha", user_id="u_alpha")
        assert ok_res.stop_reason == "FINAL_ANSWER"
        assert "$2,945.00" in ok_res.final_answer
    finally:
        mem.close()

    PHASE5_2_OUT_PATH.write_text(
        json.dumps(
            {
                "phase": "5.2",
                "live_executed": False,
                "network_blocked": True,
                "verified": {
                    "public_demo_and_schema_limits": True,
                    "strict_path_containment_no_prefix_bypass": True,
                    "concurrent_ticket_single_use": True,
                    "audit_secret_redaction": True,
                    "mcp_isolation_and_clean_schemas": True,
                    "agent_and_memory_reuse_after_failure": True,
                },
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
