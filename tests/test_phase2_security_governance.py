"""RetailMind AI — Phase 2 Security & Data Governance Verification Tests."""

from pathlib import Path
import pandas as pd
import pytest

from app import load_dataset_from_bytes
from src.retailmind.agent.auth_service import AuthorizationService
from src.retailmind.audit.logger import AuditLogger
from src.retailmind.data.loader import DatasetManager
from src.retailmind.mcp.client import RetailMindMCPClient
from src.retailmind.memory.manager import SQLiteMemoryManager
from src.retailmind.tools.implementations import generate_report, summarize_sales
from src.retailmind.tools.schemas import GenerateReportInput, ReportSectionItem, SummarizeSalesInput

WORKSPACE_ROOT = Path(__file__).resolve().parent.parent


@pytest.mark.asyncio
async def test_two_independent_sessions_isolated_across_tools_mcp_and_memory(tmp_path: Path):
    """Acceptance Criterion 1:
    Two independent sessions (user_a, user_b) with two different synthetic sales datasets
    must never mix data, tool outputs, MCP access, or SQLite memory.
    """
    sess_a, user_a = "p2_sess_a", "p2_user_a"
    sess_b, user_b = "p2_sess_b", "p2_user_b"
    DatasetManager.clear_session(sess_a)
    DatasetManager.clear_session(sess_b)

    df_a = pd.DataFrame([{"order_id": "A1", "date": "2026-01-05", "product": "Alpha", "quantity": 2, "unit_price": 100.0, "unit_cost": 40.0}])
    df_b = pd.DataFrame([{"order_id": "B1", "date": "2026-02-05", "product": "Beta", "quantity": 5, "unit_price": 100.0, "unit_cost": 60.0}])

    ds_a = DatasetManager.register_dataset(sess_a, df_a, user_id=user_a)
    ds_b = DatasetManager.register_dataset(sess_b, df_b, user_id=user_b)
    assert ds_a.fingerprint != ds_b.fingerprint

    # Independent tool results
    res_a = summarize_sales(SummarizeSalesInput(session_id=sess_a))
    res_b = summarize_sales(SummarizeSalesInput(session_id=sess_b))
    assert res_a["net_revenue"] == 200.0
    assert res_b["net_revenue"] == 500.0

    # Cross-session access via MCP must be denied
    client_a = RetailMindMCPClient(caller_user_id=user_a)
    async with client_a:
        cross_obs = await client_a.call_tool("summarize_sales", {"session_id": sess_b})
        assert cross_obs.get("status") == "error"
        assert "PERMISSION_DENIED" in str(cross_obs.get("error_code", "")) or "PERMISSION_DENIED" in str(cross_obs.get("message", ""))

    # SQLite memory isolation
    mem = SQLiteMemoryManager(db_path=tmp_path / "p2_mem.db")
    mem.record_task_memory(
        user_id=user_a,
        session_id=sess_a,
        task_id="t_a",
        query="sales?",
        dataset_fingerprint=ds_a.fingerprint,
        summary="Session A revenue is $200.00",
        task_status="SUCCESS",
        is_verified=True,
        tool_calls=[{"tool": "summarize_sales", "status": "success"}],
    )
    assert len(mem.retrieve_relevant_context(user_a, ds_a.fingerprint)) == 1
    assert len(mem.retrieve_relevant_context(user_b, ds_b.fingerprint)) == 0
    assert len(mem.retrieve_relevant_context(user_b, ds_a.fingerprint)) == 0

    DatasetManager.clear_session(sess_a)
    DatasetManager.clear_session(sess_b)


def test_dataset_swap_invalidates_old_capability_ticket(tmp_path: Path):
    """Acceptance Criterion 2 & 3:
    A capability ticket issued for Dataset A must be rejected (DATASET_FINGERPRINT_MISMATCH)
    after the session switches to Dataset B.
    """
    auth = AuthorizationService(db_path=tmp_path / "p2_auth.db")
    params = {"session_id": "s_swap", "title": "Report", "sections": [], "format": "markdown"}
    ticket = auth.issue_ticket(
        user_id="u_swap",
        session_id="s_swap",
        tool_name="generate_report",
        params=params,
        dataset_fingerprint="fp_dataset_a",
    )

    # Swapped to Dataset B -> must fail closed
    ok, reason = auth.verify_and_consume_ticket(
        ticket_id=ticket,
        user_id="u_swap",
        session_id="s_swap",
        tool_name="generate_report",
        params=params,
        dataset_fingerprint="fp_dataset_b",
    )
    assert ok is False
    assert reason == "DATASET_FINGERPRINT_MISMATCH"


@pytest.mark.asyncio
async def test_human_approval_enforced_against_bypass_forgery_replay_and_tampering():
    """Acceptance Criterion 2:
    Refuses report creation before approval, with forged/replayed tickets, or tampered content;
    succeeds only with valid fresh approval and grounded financial numbers.
    """
    sid, uid = "p2_approval_sess", "p2_approval_user"
    DatasetManager.clear_session(sid)
    DatasetManager.register_dataset(sid, WORKSPACE_ROOT / "sample_data" / "synthetic_sales.csv", user_id=uid)

    # 1. Before approval -> blocked
    pre = generate_report(
        GenerateReportInput(
            session_id=sid,
            title="Sales",
            format="markdown",
            sections=[ReportSectionItem(heading="Total", content="Revenue is $2,945.00.")],
        ),
        is_approved=False,
    )
    assert pre["status"] == "approval_required"

    # 2. Forged ticket via MCP -> denied
    args = {
        "session_id": sid,
        "title": "Sales",
        "sections": [{"heading": "Total", "content": "Revenue is $2,945.00."}],
        "format": "markdown",
    }
    client = RetailMindMCPClient(caller_user_id=uid)
    async with client:
        forged = await client.call_tool("generate_report", dict(args, auth_ticket="cap_forged_999"))
        assert forged.get("status") == "error"
        assert forged.get("error_code") == "PERMISSION_DENIED"

        # 3. Valid ticket with tampered content -> denied
        fp = DatasetManager.get_dataset_fingerprint(sid)
        auth = AuthorizationService.get_default_service()
        ticket = auth.issue_ticket(uid, sid, "generate_report", args, dataset_fingerprint=fp)

        tampered_args = dict(args, title="Tampered Title")
        tampered = await client.call_tool("generate_report", dict(tampered_args, auth_ticket=ticket))
        assert tampered.get("status") == "error"
        assert "PARAMETER_TAMPERING" in str(tampered.get("message", ""))

        # 4. Valid ticket with exact approved params -> succeeds
        ok_res = await client.call_tool("generate_report", dict(args, auth_ticket=ticket))
        assert ok_res.get("status") == "success"
        (WORKSPACE_ROOT / ok_res["file_path"]).unlink(missing_ok=True)

        # 5. Replay same ticket -> denied
        replay = await client.call_tool("generate_report", dict(args, auth_ticket=ticket))
        assert replay.get("status") == "error"
        assert "REPLAY_ATTACK" in str(replay.get("message", ""))

    DatasetManager.clear_session(sid)


def test_audit_logger_redacts_secrets_and_upload_validates_type_and_size(tmp_path: Path):
    """Verify API keys are redacted in audit logs and load_dataset_from_bytes rejects non-CSV / >10MB."""
    audit = AuditLogger(db_path=tmp_path / "p2_audit.db")
    audit.log_event(
        task_id="t_sec",
        user_id="u_sec",
        session_id="s_sec",
        tool_name="summarize_sales",
        action_type="READ",
        decision="ALLOWED",
        authorization_outcome="OK",
        execution_status="SUCCESS",
        reason_code="TEST",
        details={"gemini_api_key": "AIzaSyDummySecretKey12345678901234567890"},
    )
    events = audit.query_events(user_id="u_sec")
    assert len(events) == 1
    assert "AIzaSy" not in str(events[0])
    assert "[REDACTED_SECRET]" in str(events[0])

    with pytest.raises(ValueError, match="only .csv"):
        load_dataset_from_bytes(b"a,b\n1,2\n", "malicious.xlsx")

    with pytest.raises(ValueError, match="10 MB"):
        load_dataset_from_bytes(b"x" * (10 * 1024 * 1024 + 1), "huge.csv")


def test_sqlite_auth_db_legacy_migration_preserves_existing_tickets(tmp_path: Path):
    """Verify legacy auth.db without dataset_fingerprint column migrates cleanly without losing existing tickets."""
    import sqlite3
    import time

    db_path = tmp_path / "legacy_auth.db"
    conn = sqlite3.connect(str(db_path))
    conn.execute(
        """
        CREATE TABLE auth_tickets (
            ticket_id TEXT PRIMARY KEY,
            user_id TEXT NOT NULL,
            session_id TEXT NOT NULL,
            tool_name TEXT NOT NULL,
            params_hash TEXT NOT NULL,
            created_at REAL NOT NULL,
            expires_at REAL NOT NULL,
            is_used INTEGER NOT NULL DEFAULT 0
        );
        """
    )
    from src.retailmind.agent.auth_service import compute_parameters_hash
    params = {"session_id": "s_old", "title": "Legacy", "sections": [], "format": "markdown"}
    now = time.time()
    conn.execute(
        "INSERT INTO auth_tickets VALUES (?, ?, ?, ?, ?, ?, ?, 0);",
        ("cap_legacy_1", "u_old", "s_old", "generate_report", compute_parameters_hash(params), now, now + 120),
    )
    conn.commit()
    conn.close()

    # Initialize AuthorizationService on legacy DB -> migrates schema safely
    auth = AuthorizationService(db_path=db_path)
    cols = {r["name"] for r in auth._get_connection().execute("PRAGMA table_info(auth_tickets);").fetchall()}
    assert "dataset_fingerprint" in cols

    # Pre-existing ticket row is preserved and still usable
    ok, reason = auth.verify_and_consume_ticket(
        ticket_id="cap_legacy_1",
        user_id="u_old",
        session_id="s_old",
        tool_name="generate_report",
        params=params,
        dataset_fingerprint="any_fp",
    )
    assert ok is True
    assert reason == "AUTHORIZED"


def test_two_mode_upload_policy_public_demo_vs_trusted_local(monkeypatch):
    """Verify Public Demo rejects custom CSVs (even with ENVIRONMENT=production or localhost)
    while Trusted Local accepts valid CSVs only with explicit secret + loopback binding.
    """
    from src.retailmind.data.loader import verify_approved_synthetic_dataset

    df_custom = pd.DataFrame([{"date": "2026-01-10", "product": "X", "quantity": 1, "unit_price": 10.0}])

    # 1. Public Demo with ENVIRONMENT=production -> MUST reject custom CSV
    monkeypatch.setenv("ENVIRONMENT", "production")
    monkeypatch.setenv("RENDER", "true")
    monkeypatch.setenv("STREAMLIT_SERVER_ADDRESS", "127.0.0.1")
    monkeypatch.delenv("RETAILMIND_LOCAL_DEV_SECRET", raising=False)
    ok_pub, reason_pub = verify_approved_synthetic_dataset("custom.csv", df_custom, force_test_mode=False)
    assert ok_pub is False
    assert "UNAUTHENTICATED_DEMO_RESTRICTION" in reason_pub

    # 2. Public Demo still allows approved bundled synthetic_sales.csv
    sample_path = WORKSPACE_ROOT / "sample_data" / "synthetic_sales.csv"
    sample_df = pd.read_csv(sample_path, dtype=str)
    ok_sample, _ = verify_approved_synthetic_dataset(sample_path, sample_df, force_test_mode=False)
    assert ok_sample is True

    # 3. Trusted Local: loopback + explicit RETAILMIND_LOCAL_DEV_SECRET -> allowed
    monkeypatch.setenv("RETAILMIND_LOCAL_DEV_SECRET", "my-trusted-local-secret")
    ok_tl, reason_tl = verify_approved_synthetic_dataset(
        "custom.csv", df_custom, force_test_mode=False, auth_token="my-trusted-local-secret"
    )
    assert ok_tl is True
    assert reason_tl == ""
