"""Regression tests for Dataset Lifecycle & Client Privacy guarantees (zero Gemini API calls)."""

from pathlib import Path
from unittest.mock import patch
import pytest

from src.retailmind.agent.loop import RetailMindAgent
from src.retailmind.data.loader import DatasetManager


def test_agent_blocks_execution_when_no_active_dataset(tmp_path: Path, monkeypatch):
    """RetailMindAgent.run_task must fail closed before calling Gemini if no dataset is loaded."""
    monkeypatch.setenv("RETAILMIND_DATA_DIR", str(tmp_path / "rm_data"))
    monkeypatch.setenv("GEMINI_API_KEY", "test-dummy-key-never-called")

    agent = RetailMindAgent(model_id="gemini-2.5-flash", execution_transport="direct")

    with patch("google.genai.Client") as mock_client:
        res = agent.run_task(
            user_query="What is total revenue?",
            session_id="sess_empty_01",
            user_id="user_test_01",
            csv_path=None,
            language="ar",
        )
        mock_client.return_value.models.generate_content.assert_not_called()

    assert res.stop_reason == "NO_ACTIVE_DATASET"
    assert res.turns_executed == 0
    assert res.total_cost_usd == 0.0
    assert "لا يوجد ملف بيانات نشط" in res.final_answer


def test_agent_blocks_execution_on_invalid_csv(tmp_path: Path, monkeypatch):
    """RetailMindAgent.run_task must fail closed before calling Gemini when given an invalid CSV."""
    monkeypatch.setenv("RETAILMIND_DATA_DIR", str(tmp_path / "rm_data"))
    monkeypatch.setenv("GEMINI_API_KEY", "test-dummy-key-never-called")

    bad_csv = tmp_path / "bad.csv"
    bad_csv.write_text("foo,bar\n1,2\n", encoding="utf-8")

    agent = RetailMindAgent(model_id="gemini-2.5-flash", execution_transport="direct")

    with patch("google.genai.Client") as mock_client:
        res = agent.run_task(
            user_query="Summarize sales",
            session_id="sess_bad_csv_01",
            user_id="user_test_02",
            csv_path=str(bad_csv),
            language="en",
        )
        mock_client.return_value.models.generate_content.assert_not_called()

    assert res.stop_reason == "INVALID_DATASET"
    assert res.turns_executed == 0
    assert res.total_cost_usd == 0.0


def test_session_termination_cleans_snapshot_without_deleting_originals_or_memory(tmp_path: Path, monkeypatch):
    """terminate_session_state removes temporary session snapshot but preserves original CSV, reports, and SQLite DBs."""
    monkeypatch.setenv("RETAILMIND_DATA_DIR", str(tmp_path / "rm_data"))
    monkeypatch.setenv("RETAILMIND_LOCAL_DEV_SECRET", "dev-secret-test")

    from app import terminate_session_state
    from src.retailmind.memory.manager import SQLiteMemoryManager

    sample_src = Path(__file__).resolve().parent.parent / "sample_data" / "synthetic_sales.csv"
    sess_id = "sess_cleanup_01"
    user_id = "user_cleanup_01"

    processed = DatasetManager.register_dataset(sess_id, sample_src, user_id=user_id)
    snapshot_p = Path(processed.snapshot_path)
    assert snapshot_p.exists()

    mem = SQLiteMemoryManager()
    mem.record_task_memory(
        task_id="t_keep_01",
        user_id=user_id,
        session_id=sess_id,
        dataset_fingerprint=processed.fingerprint,
        query="Total revenue?",
        summary="Revenue=$2945",
        tool_calls=[{"tool": "summarize_sales", "status": "success"}],
        is_verified=True,
        task_status="SUCCESS",
    )
    mem.close()

    state = {
        "session_id": sess_id,
        "user_id": user_id,
        "local_dev_token": "dev-secret-test",
        "pending_approval": {"title": "Report"},
        "dataset_loaded": True,
        "active_csv_path": str(snapshot_p),
        "chat_history": [{"role": "user", "content": "hi"}],
        "language": "ar",
    }

    new_sess = terminate_session_state(state)

    assert new_sess != sess_id
    assert state["dataset_loaded"] is False
    assert state["local_dev_token"] is None
    assert state["pending_approval"] is None
    assert not snapshot_p.exists()
    assert not DatasetManager.has_dataset(sess_id)
    assert sample_src.exists()

    mem2 = SQLiteMemoryManager()
    recalled = mem2.retrieve_relevant_context(user_id=user_id, dataset_fingerprint=processed.fingerprint)
    mem2.close()
    assert len(recalled) == 1
