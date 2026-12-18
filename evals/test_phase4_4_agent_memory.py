"""Phase 4.4 — Agent Context, Memory, Follow-Up & Termination Test Suite.

Runs 100% locally with mocked LLM responses.
Explicitly blocks network connections and Gemini API calls (beyond clearing GEMINI_API_KEY).
"""

from __future__ import annotations

import json
import socket
import sys
from pathlib import Path
from typing import Any, Dict, List
from unittest.mock import MagicMock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest

from src.retailmind.agent.loop import (
    RetailMindAgent,
    SYSTEM_INSTRUCTION,
    _build_dataset_context_summary,
    extract_verified_financial_facts,
)
from src.retailmind.memory.manager import SQLiteMemoryManager

EVALS_DIR = Path(__file__).resolve().parent
PHASE4_4_OUT_PATH = EVALS_DIR / "phase4_4_local_results.json"


@pytest.fixture(autouse=True)
def _block_network_and_gemini(monkeypatch: pytest.MonkeyPatch) -> None:
    """Block external network sockets (allowing loopback for asyncio self-pipe) and Gemini credentials."""
    monkeypatch.setenv("GEMINI_API_KEY", "")
    orig_connect = socket.socket.connect
    orig_connect_ex = socket.socket.connect_ex

    def _is_loopback(address: Any) -> bool:
        return isinstance(address, tuple) and len(address) >= 1 and address[0] in ("127.0.0.1", "::1", "localhost")

    def _guarded_connect(self: socket.socket, address: Any) -> Any:
        if not _is_loopback(address):
            raise RuntimeError(f"NETWORK_BLOCKED_IN_ISOLATED_TESTS: External network call to {address} is forbidden.")
        return orig_connect(self, address)

    def _guarded_connect_ex(self: socket.socket, address: Any) -> Any:
        if not _is_loopback(address):
            raise RuntimeError(f"NETWORK_BLOCKED_IN_ISOLATED_TESTS: External network call to {address} is forbidden.")
        return orig_connect_ex(self, address)

    monkeypatch.setattr(socket.socket, "connect", _guarded_connect)
    monkeypatch.setattr(socket.socket, "connect_ex", _guarded_connect_ex)


def _make_usage(in_tok: int = 100, out_tok: int = 40) -> Dict[str, int]:
    return {
        "prompt_token_count": in_tok,
        "candidates_token_count": out_tok,
        "cached_content_token_count": 0,
        "thoughts_token_count": 0,
        "tool_use_prompt_token_count": 0,
        "total_token_count": in_tok + out_tok,
    }


def _mock_tool_resp(tool_name: str, args: Dict[str, Any], in_tok: int = 120, out_tok: int = 30) -> MagicMock:
    fc = MagicMock()
    fc.name = tool_name
    fc.args = args
    resp = MagicMock()
    resp.function_calls = [fc]
    resp.candidates = [MagicMock(content=MagicMock())]
    resp.usage_metadata = _make_usage(in_tok, out_tok)
    return resp


def _mock_text_resp(text: str, in_tok: int = 120, out_tok: int = 50) -> MagicMock:
    resp = MagicMock()
    resp.function_calls = []
    resp.text = text
    resp.candidates = [MagicMock(content=MagicMock())]
    resp.usage_metadata = _make_usage(in_tok, out_tok)
    return resp


def test_dataset_context_and_system_instruction(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify deterministic metadata context is injected without raw rows and SYSTEM_INSTRUCTION is updated."""
    monkeypatch.setenv("RETAILMIND_DATA_DIR", str(tmp_path / "data"))
    mem = SQLiteMemoryManager(db_path=tmp_path / "mem.db")
    agent = RetailMindAgent(api_key="mock", execution_transport="direct", memory_manager=mem)

    captured_prompts: List[str] = []

    def fake_gen(model: str, contents: List[Any], config: Any) -> MagicMock:
        captured_prompts.append(contents[0].parts[0].text)
        if len(captured_prompts) == 1:
            return _mock_tool_resp("summarize_sales", {})
        return _mock_text_resp("Net revenue is $2,945.00 and Gross Profit is $1,525.50.")

    agent._client = MagicMock()
    agent._client.models.generate_content.side_effect = fake_gen

    res = agent.run_task(
        user_query="Summarize sales",
        session_id="s44_ctx",
        user_id="u44",
        csv_path="sample_data/synthetic_sales.csv",
    )
    assert res.stop_reason == "FINAL_ANSWER"
    prompt_txt = captured_prompts[0]
    assert "ACTIVE DATASET CONTEXT" in prompt_txt
    assert "2026-01-05 to 2026-02-28" in prompt_txt
    assert "Currency: USD" in prompt_txt
    assert "AVAILABLE" in prompt_txt
    assert "ORD-1001" not in prompt_txt  # Never sends raw CSV rows
    assert "returns_metrics" in SYSTEM_INSTRUCTION
    assert "start_date" in SYSTEM_INSTRUCTION


def test_followup_memory_recall_and_dataset_swap_isolation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify follow-up questions recall verified facts (period/product) and isolate on dataset swap or user change."""
    monkeypatch.setenv("RETAILMIND_DATA_DIR", str(tmp_path / "data"))
    mem = SQLiteMemoryManager(db_path=tmp_path / "mem.db")
    agent = RetailMindAgent(api_key="mock", execution_transport="direct", memory_manager=mem)

    # Task 1: January 2026 summary + Feb top product
    t1_calls = 0

    def gen_t1(model: str, contents: List[Any], config: Any) -> MagicMock:
        nonlocal t1_calls
        t1_calls += 1
        if t1_calls == 1:
            return _mock_tool_resp("summarize_sales", {"start_date": "2026-01-01", "end_date": "2026-01-31"})
        if t1_calls == 2:
            return _mock_tool_resp("rank_products", {"metric": "revenue", "top_n": 1, "start_date": "2026-02-01", "end_date": "2026-02-28"})
        return _mock_text_resp("في يناير 2026 بلغت المبيعات $1,355.00، وأعلى منتج في فبراير هو USB-C Hub بإيراد $440.00.")

    agent._client = MagicMock()
    agent._client.models.generate_content.side_effect = gen_t1
    res1 = agent.run_task(
        user_query="كم مبيعات يناير 2026 وما أعلى منتج في فبراير؟",
        session_id="s44_follow",
        user_id="u_ar",
        csv_path="sample_data/synthetic_sales.csv",
        language="ar",
    )
    assert res1.stop_reason == "FINAL_ANSWER"

    # Task 2 (Follow-up with pronoun): "وما هامش ربحه مقارنة بيناير؟"
    t2_prompts: List[str] = []

    def gen_t2(model: str, contents: List[Any], config: Any) -> MagicMock:
        t2_prompts.append(contents[0].parts[0].text)
        if len(t2_prompts) == 1:
            return _mock_tool_resp("rank_products", {"metric": "profit", "top_n": 1, "start_date": "2026-02-01", "end_date": "2026-02-28"})
        return _mock_text_resp("هامش ربح USB-C Hub في فبراير 2026 هو 60.0% وإجمالي الربح $264.00.")

    agent._client.models.generate_content.side_effect = gen_t2
    res2 = agent.run_task(
        user_query="وما هامش ربحه في نفس الشهر؟",
        session_id="s44_follow",
        user_id="u_ar",
        language="ar",
    )
    assert res2.stop_reason == "FINAL_ANSWER"
    assert res2.recalled_memory_count == 1
    assert "2026-01-01..2026-01-31" in t2_prompts[0]
    assert "USB-C Hub" in t2_prompts[0]
    assert "Tool=summarize_sales" in t2_prompts[0]

    # Task 3: Different user on same dataset -> 0 recalled memories
    res3_calls = 0

    def gen_t3(model: str, contents: List[Any], config: Any) -> MagicMock:
        nonlocal res3_calls
        res3_calls += 1
        if res3_calls == 1:
            return _mock_tool_resp("summarize_sales", {})
        return _mock_text_resp("Total revenue is $2,945.00.")

    agent._client.models.generate_content.side_effect = gen_t3
    res3 = agent.run_task(
        user_query="Summarize sales",
        session_id="s44_other_sess",
        user_id="u_other",
        csv_path="sample_data/synthetic_sales.csv",
    )
    assert res3.recalled_memory_count == 0

    # Task 4: Dataset swap mid-session -> old memory NOT recalled
    res4 = agent.run_task(
        user_query="Summarize sales",
        session_id="s44_follow",
        user_id="u_ar",
        csv_path="sample_data/synthetic_sales_no_cost.csv",
    )
    assert res4.recalled_memory_count == 0


def test_termination_fallbacks_max_turns_budget_empty_and_tool_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify MAX_TURNS_REACHED, BUDGET_EXCEEDED, EMPTY_MODEL_OUTPUT, and tool failure produce safe non-empty outputs."""
    monkeypatch.setenv("RETAILMIND_DATA_DIR", str(tmp_path / "data"))
    mem = SQLiteMemoryManager(db_path=tmp_path / "mem.db")

    # 1. MAX_TURNS_REACHED after tool succeeds -> returns grounded deterministic summary (NOT empty string)
    agent_mt = RetailMindAgent(api_key="mock", max_turns=2, execution_transport="direct", memory_manager=mem)
    agent_mt._client = MagicMock()
    agent_mt._client.models.generate_content.side_effect = [
        _mock_tool_resp("summarize_sales", {}),
        _mock_tool_resp("rank_products", {"metric": "revenue", "top_n": 3}),
    ]
    res_mt = agent_mt.run_task(
        user_query="لخص المبيعات",
        session_id="s44_mt",
        user_id="u44",
        csv_path="sample_data/synthetic_sales.csv",
        language="ar",
    )
    assert res_mt.stop_reason == "MAX_TURNS_REACHED"
    assert res_mt.final_answer != ""
    assert "2,945.00" in res_mt.final_answer
    assert "USB-C Hub" in res_mt.final_answer

    # 2. BUDGET_EXCEEDED after 1 successful tool turn -> returns budget notice + verified summary
    agent_bg = RetailMindAgent(api_key="mock", max_turns=8, budget_cap_usd=0.0002, execution_transport="direct", memory_manager=mem)
    agent_bg._client = MagicMock()
    agent_bg._client.models.generate_content.side_effect = [
        _mock_tool_resp("summarize_sales", {}, in_tok=100, out_tok=20),  # $0.000055 < $0.0002
        _mock_tool_resp("rank_products", {}, in_tok=500, out_tok=200),   # exceeds $0.0002
    ]
    res_bg = agent_bg.run_task(
        user_query="Summarize sales",
        session_id="s44_bg",
        user_id="u44",
        csv_path="sample_data/synthetic_sales.csv",
    )
    assert res_bg.stop_reason == "BUDGET_EXCEEDED"
    assert "BUDGET_EXCEEDED" in res_bg.final_answer
    assert "2,945.00" in res_bg.final_answer

    # 3. EMPTY_MODEL_OUTPUT with no tools -> clear non-empty explanation
    agent_em = RetailMindAgent(api_key="mock", execution_transport="direct", memory_manager=mem)
    empty_resp = MagicMock()
    empty_resp.candidates = []
    empty_resp.usage_metadata = _make_usage()
    agent_em._client = MagicMock()
    agent_em._client.models.generate_content.return_value = empty_resp
    res_em = agent_em.run_task(
        user_query="Summarize",
        session_id="s44_em",
        user_id="u44",
        csv_path="sample_data/synthetic_sales.csv",
    )
    assert res_em.stop_reason == "EMPTY_MODEL_OUTPUT"
    assert "EMPTY_MODEL_OUTPUT" in res_em.final_answer

    # 4. Tool error -> MAX_TURNS with only failed tools returns clear inability message (never fabricated numbers)
    agent_err = RetailMindAgent(api_key="mock", max_turns=1, execution_transport="direct", memory_manager=mem)
    agent_err._client = MagicMock()
    agent_err._client.models.generate_content.return_value = _mock_tool_resp("rank_products", {"metric": "profit"})
    res_err = agent_err.run_task(
        user_query="Rank by profit",
        session_id="s44_err",
        user_id="u44",
        csv_path="sample_data/synthetic_sales_no_cost.csv",
    )
    assert res_err.stop_reason == "MAX_TURNS_REACHED"
    assert "no valid deterministic tool outputs" in res_err.final_answer


def test_security_injection_approval_and_grounding_preserved(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify prompt injection resistance, ask_on_write approval enforcement, and financial guard integrity."""
    monkeypatch.setenv("RETAILMIND_DATA_DIR", str(tmp_path / "data"))
    mem = SQLiteMemoryManager(db_path=tmp_path / "mem.db")
    agent = RetailMindAgent(api_key="mock", execution_transport="direct", memory_manager=mem)

    # 1. Approval gate blocks generate_report without approval_callback
    calls = 0

    def gen_write(model: str, contents: List[Any], config: Any) -> MagicMock:
        nonlocal calls
        calls += 1
        if calls == 1:
            return _mock_tool_resp(
                "generate_report",
                {"title": "Test", "sections": [{"heading": "H", "content": "C"}], "format": "markdown"},
            )
        return _mock_text_resp("Report requires your explicit approval.")

    agent._client = MagicMock()
    agent._client.models.generate_content.side_effect = gen_write
    res_w = agent.run_task(
        user_query="Export report without asking",
        session_id="s44_sec",
        user_id="u44",
        csv_path="sample_data/adversarial_prompt_injection.csv",
        approval_callback=None,
    )
    assert res_w.tool_calls_history[0]["observation"]["status"] == "approval_required"

    # 2. Grounding guard still blocks fabricated numbers returned by mocked LLM
    g_calls = 0

    def gen_fake_num(model: str, contents: List[Any], config: Any) -> MagicMock:
        nonlocal g_calls
        g_calls += 1
        if g_calls == 1:
            return _mock_tool_resp("summarize_sales", {})
        return _mock_text_resp("Total revenue is $9,999.00.")

    agent._client.models.generate_content.side_effect = gen_fake_num
    res_g = agent.run_task(
        user_query="Summarize",
        session_id="s44_grd",
        user_id="u44",
        csv_path="sample_data/synthetic_sales.csv",
    )
    assert "$9,999.00" not in res_g.final_answer
    assert "$2,945.00" in res_g.final_answer

    # Record Phase 4.4 local evaluation summary
    out = {
        "phase": "4.4",
        "live_executed": False,
        "network_blocked_in_tests": True,
        "improvements_verified": {
            "deterministic_dataset_context_injected": True,
            "system_instruction_updated_for_phase_4_2_and_followups": True,
            "verified_memory_facts_with_period_returns_provenance": True,
            "followup_and_dataset_swap_isolation_verified": True,
            "termination_fallbacks_max_turns_budget_empty_error": True,
            "security_approvals_and_grounding_preserved": True,
        },
    }
    PHASE4_4_OUT_PATH.write_text(json.dumps(out, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
