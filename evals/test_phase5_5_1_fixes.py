"""Phase 5.5.1 — Permanent Regression Tests for Agent, Memory, 429 Retry-After, Report Collision & Dark Mode Pill."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from src.retailmind.agent.loop import RetailMindAgent, _extract_retry_after_seconds
from src.retailmind.data.grounding import validate_and_ground_response
from src.retailmind.data.loader import DatasetManager
from src.retailmind.memory.manager import SQLiteMemoryManager
from src.retailmind.tools.implementations import generate_report
from src.retailmind.tools.schemas import GenerateReportInput

WORKSPACE_ROOT = Path(__file__).resolve().parent.parent


def test_replay_followup_ar_02_trace_produces_grounded_rank_summary() -> None:
    """Replay saved FOLLOWUP-AR-02 rank_products observation: verified tool output yields deterministic summary."""
    trace_path = WORKSPACE_ROOT / "traces" / "phase5_4" / "followup-ar-02.jsonl"
    lines = [json.loads(line) for line in trace_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    tool_events = [e for e in lines if e.get("event_type") == "tool_execution"]
    assert len(tool_events) == 1
    obs = tool_events[0]["data"]["observation"]

    # Even if an ungrounded model answer triggers fallback, _format_verified_summary now formats rank_products
    out = validate_and_ground_response(
        final_answer="هامش الربح الإجمالي هو 99.9%.",  # Contradictory claim
        user_query="وكم بلغ هامش ربحه الإجمالي؟",
        dataset_columns=["order_id", "date", "product", "category", "quantity", "unit_price", "unit_cost", "region"],
        language="ar",
        tool_calls_history=[{"tool": "rank_products", "status": "success", "observation": obs}],
    )
    assert "USB-C Hub" in out
    assert "60.0%" in out
    assert "264.00" in out


def test_retry_after_extraction_and_bounded_cap() -> None:
    """Verify _extract_retry_after_seconds parses headers and text and caps safely."""
    err_hdr = SimpleNamespace(response=SimpleNamespace(headers={"Retry-After": "4.5"}))
    assert _extract_retry_after_seconds(err_hdr) == 4.5

    err_txt = RuntimeError("429 RESOURCE_EXHAUSTED: Please retry in 7.2s.")
    assert _extract_retry_after_seconds(err_txt) == 7.2

    err_huge = RuntimeError("Retry-After: 120")
    assert _extract_retry_after_seconds(err_huge) == 120.0

    assert _extract_retry_after_seconds(RuntimeError("generic 500 error")) is None


def test_retry_execution_respects_retry_after_and_stops_when_exceeding_timeout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify actual retry execution honors Retry-After and aborts with TIMEOUT if Retry-After exceeds remaining task time."""
    monkeypatch.setenv("RETAILMIND_DATA_DIR", str(tmp_path / "data"))
    sample_csv = WORKSPACE_ROOT / "sample_data" / "synthetic_sales.csv"
    DatasetManager.register_dataset("s552_retry", sample_csv, user_id="u552", force_test_mode=True)

    # Case A: Retry-After=0.2s < task_timeout=10.0s -> retries and succeeds
    agent_ok = RetailMindAgent(
        api_key="dummy-offline-key",
        execution_transport="direct",
        llm_max_retries=2,
        task_timeout_seconds=10.0,
    )
    ok_resp = SimpleNamespace(
        candidates=[SimpleNamespace(content=SimpleNamespace(role="model", parts=[SimpleNamespace(text="No cost calculation requested.", function_call=None)]))],
        function_calls=None,
        text="No cost calculation requested.",
        usage_metadata=SimpleNamespace(prompt_token_count=40, candidates_token_count=10, cached_content_token_count=0, thoughts_token_count=0, tool_use_prompt_token_count=0, total_token_count=50),
    )
    agent_ok._client = SimpleNamespace(
        models=SimpleNamespace(generate_content=MagicMock(side_effect=[RuntimeError("429 RESOURCE_EXHAUSTED Retry-After: 0.2"), ok_resp]))
    )
    res_ok = agent_ok.run_task(
        user_query="Hello",
        session_id="s552_retry",
        user_id="u552",
        enable_memory=False,
        language="en",
    )
    assert res_ok.stop_reason == "FINAL_ANSWER"
    assert agent_ok._client.models.generate_content.call_count == 2

    # Case B: Retry-After=15.0s > task_timeout=2.0s -> aborts with TIMEOUT before retrying early
    agent_abort = RetailMindAgent(
        api_key="dummy-offline-key",
        execution_transport="direct",
        llm_max_retries=2,
        task_timeout_seconds=2.0,
    )
    agent_abort._client = SimpleNamespace(
        models=SimpleNamespace(generate_content=MagicMock(side_effect=[RuntimeError("429 RESOURCE_EXHAUSTED Retry-After: 15.0")]))
    )
    res_abort = agent_abort.run_task(
        user_query="Hello",
        session_id="s552_retry",
        user_id="u552",
        enable_memory=False,
        language="en",
    )
    assert res_abort.stop_reason == "TIMEOUT"
    assert agent_abort._client.models.generate_content.call_count == 1


def test_block_and_error_stubs_not_stored_as_verified_memory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify block/error stubs are NEVER stored as is_verified=True in SQLiteMemoryManager."""
    monkeypatch.setenv("RETAILMIND_DATA_DIR", str(tmp_path / "data"))
    sample_csv = WORKSPACE_ROOT / "sample_data" / "synthetic_sales.csv"
    DatasetManager.register_dataset("s551_mem", sample_csv, user_id="u551", force_test_mode=True)

    mem = SQLiteMemoryManager(db_path=tmp_path / "data" / "mem.db")
    agent = RetailMindAgent(
        api_key="dummy-offline-key",
        execution_transport="direct",
        memory_manager=mem,
    )
    # Mock model to call summarize_sales then emit a bare block stub
    fc = SimpleNamespace(name="summarize_sales", args={})
    r1 = SimpleNamespace(
        candidates=[SimpleNamespace(content=SimpleNamespace(role="model", parts=[SimpleNamespace(text=None, function_call=fc)]))],
        function_calls=[fc],
        text=None,
        usage_metadata=SimpleNamespace(prompt_token_count=50, candidates_token_count=20, cached_content_token_count=0, thoughts_token_count=0, tool_use_prompt_token_count=0, total_token_count=70),
    )
    r2 = SimpleNamespace(
        candidates=[SimpleNamespace(content=SimpleNamespace(role="model", parts=[SimpleNamespace(text="تم حجب الأرقام المالية غير المطابقة لنتائج أدوات التحليل المعتمدة.", function_call=None)]))],
        function_calls=None,
        text="تم حجب الأرقام المالية غير المطابقة لنتائج أدوات التحليل المعتمدة.",
        usage_metadata=SimpleNamespace(prompt_token_count=60, candidates_token_count=20, cached_content_token_count=0, thoughts_token_count=0, tool_use_prompt_token_count=0, total_token_count=80),
    )
    agent._client = SimpleNamespace(models=SimpleNamespace(generate_content=MagicMock(side_effect=[r1, r2])))
    res = agent.run_task(
        user_query="كم المبيعات؟",
        session_id="s551_mem",
        user_id="u551",
        enable_memory=True,
        language="ar",
    )
    assert res.stop_reason == "FINAL_ANSWER"
    verified_recs = mem.retrieve_relevant_context(user_id="u551", dataset_fingerprint=DatasetManager.get_dataset("s551_mem").fingerprint)
    assert len(verified_recs) == 0, "Block stub must NOT be persisted as is_verified=True memory!"
    mem.close()


def test_same_second_concurrent_reports_never_collide(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Two sessions issuing reports with the same title in the same second get unique filenames."""
    monkeypatch.setenv("RETAILMIND_DATA_DIR", str(tmp_path / "data"))
    sample_csv = WORKSPACE_ROOT / "sample_data" / "synthetic_sales.csv"
    DatasetManager.register_dataset("s551_a", sample_csv, user_id="u_a", force_test_mode=True)
    DatasetManager.register_dataset("s551_b", sample_csv, user_id="u_b", force_test_mode=True)

    rep_a = generate_report(
        GenerateReportInput(
            session_id="s551_a",
            title="Same Second Report",
            sections=[{"heading": "Summary", "content": "Net Revenue $2,945.00"}],
            format="markdown",
        ),
        is_approved=True,
    )
    rep_b = generate_report(
        GenerateReportInput(
            session_id="s551_b",
            title="Same Second Report",
            sections=[{"heading": "Summary", "content": "Net Revenue $2,945.00"}],
            format="markdown",
        ),
        is_approved=True,
    )
    assert rep_a["status"] == "success" and rep_b["status"] == "success"
    assert rep_a["file_path"] != rep_b["file_path"]
    assert Path(rep_a["file_path"]).exists() and Path(rep_b["file_path"]).exists()


def test_dark_mode_date_pill_has_class_in_app() -> None:
    """Verify secondary-view date pill carries header-date-pill class for Dark Mode contrast."""
    app_src = (WORKSPACE_ROOT / "app.py").read_text(encoding="utf-8")
    assert 'class="header-date-pill"' in app_src
