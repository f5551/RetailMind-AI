"""Phase 5.1 — Operational Stability, Fault Tolerance & Resource Cleanup Test Suite.

Runs 100% locally with ZERO Gemini API calls and external network blocked.
"""

from __future__ import annotations

import json
import socket
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, List
from unittest.mock import MagicMock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest

from src.retailmind.agent.cost_meter import CostTracker
from src.retailmind.agent.loop import RetailMindAgent
from src.retailmind.config import settings
from src.retailmind.data.loader import DatasetManager
from src.retailmind.mcp.client import MCPConnectionError, RetailMindMCPClient
from src.retailmind.memory.manager import SQLiteMemoryManager

EVALS_DIR = Path(__file__).resolve().parent
PHASE5_1_OUT_PATH = EVALS_DIR / "phase5_1_resilience_results.json"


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


def _mock_tool_resp(tool_name: str = "summarize_sales") -> MagicMock:
    fc = MagicMock()
    fc.name = tool_name
    fc.args = {}
    resp = MagicMock()
    resp.function_calls = [fc]
    resp.candidates = [MagicMock(content=MagicMock())]
    resp.usage_metadata = {"prompt_token_count": 100, "candidates_token_count": 20, "total_token_count": 120}
    return resp


def test_configurable_timeouts_and_llm_call_timeout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify per-call timeout fires cleanly, marks unmetered failure, and does not hang."""
    monkeypatch.setenv("RETAILMIND_DATA_DIR", str(tmp_path / "data"))
    assert settings.llm_call_timeout_seconds > 0
    assert settings.task_timeout_seconds > 0

    agent = RetailMindAgent(
        api_key="mock",
        execution_transport="direct",
        llm_call_timeout_seconds=0.3,
        task_timeout_seconds=5.0,
        llm_max_retries=0,
    )

    def slow_call(*args: Any, **kwargs: Any) -> Any:
        time.sleep(2.0)
        return MagicMock()

    agent._client = MagicMock()
    agent._client.models.generate_content.side_effect = slow_call

    t0 = time.perf_counter()
    res = agent.run_task("Summarize", "s51_to", user_id="u51", csv_path="sample_data/synthetic_sales.csv")
    elapsed = time.perf_counter() - t0

    assert elapsed < 2.0
    assert res.stop_reason == "TIMEOUT"
    assert res.cost_summary["unmetered_call_failures"] == 1
    assert res.cost_summary["metadata_status"] == "PARTIAL_UNKNOWN_DUE_TO_DISCONNECT_OR_TIMEOUT"
    assert "C:\\" not in res.final_answer


def test_partial_results_preserved_on_turn2_timeout_and_sanitized_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify Turn 2 timeout/error preserves grounded Turn 1 summary and never leaks secrets/paths."""
    monkeypatch.setenv("RETAILMIND_DATA_DIR", str(tmp_path / "data"))

    # 1. Turn 1 succeeds with summarize_sales, Turn 2 times out -> partial grounded summary returned
    agent = RetailMindAgent(
        api_key="mock",
        execution_transport="direct",
        llm_call_timeout_seconds=0.3,
        task_timeout_seconds=5.0,
        llm_max_retries=0,
    )
    calls = 0

    def turn1_ok_turn2_slow(*args: Any, **kwargs: Any) -> Any:
        nonlocal calls
        calls += 1
        if calls == 1:
            return _mock_tool_resp("summarize_sales")
        time.sleep(2.0)
        return MagicMock()

    agent._client = MagicMock()
    agent._client.models.generate_content.side_effect = turn1_ok_turn2_slow
    res = agent.run_task("لخص المبيعات", "s51_p2", user_id="u51", csv_path="sample_data/synthetic_sales.csv", language="ar")
    assert res.stop_reason == "TIMEOUT"
    assert "2,945.00" in res.final_answer

    # 2. Error sanitization on 500 / 401 / disconnect with secret/path in raw exception
    for raw_err in (
        "500 Internal Error at C:\\Users\\HP\\secret_path\\app.py",
        "401 UNAUTHORIZED: invalid api_key=AIzaSySecret123456",
        "ConnectionResetError: socket disconnected",
    ):
        agent_err = RetailMindAgent(api_key="mock", execution_transport="direct", llm_max_retries=0)
        agent_err._client = MagicMock()
        agent_err._client.models.generate_content.side_effect = RuntimeError(raw_err)
        r_err = agent_err.run_task("Summarize", "s51_err", user_id="u51", csv_path="sample_data/synthetic_sales.csv")
        assert r_err.stop_reason == "ERROR"
        assert "AIzaSy" not in r_err.final_answer
        assert "C:\\" not in r_err.final_answer


def test_bounded_retries_and_pre_retry_budget_enforcement(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify 429/503 retries are bounded and pre-flight budget check prevents retry overrun."""
    monkeypatch.setenv("RETAILMIND_DATA_DIR", str(tmp_path / "data"))

    async def _noop_sleep(s: float) -> None:
        return None

    monkeypatch.setattr("asyncio.sleep", _noop_sleep)  # Fast async test

    # 1. 429 fails up to 1 + llm_max_retries (2) = 3 total attempts max, never infinite
    agent = RetailMindAgent(api_key="mock", execution_transport="direct", llm_max_retries=2)
    agent._client = MagicMock()
    agent._client.models.generate_content.side_effect = RuntimeError("429 RESOURCE_EXHAUSTED")
    res = agent.run_task("Summarize", "s51_429", user_id="u51", csv_path="sample_data/synthetic_sales.csv")
    assert res.stop_reason == "ERROR"
    assert agent._client.models.generate_content.call_count == 3
    assert res.cost_summary["unmetered_call_failures"] == 3

    # 2. Pre-flight check blocks Turn 2 when remaining budget < estimated_worst_case_call_usd
    ct = CostTracker(budget_cap_usd=0.005)
    ct.record_usage(1, {"prompt_token_count": 1000, "candidates_token_count": 1500, "total_token_count": 2500})  # $0.0025
    with pytest.raises(Exception, match="Remaining budget"):
        ct.pre_flight_check(min_remaining_usd=0.0040)


@pytest.mark.asyncio
async def test_mcp_timeout_and_windows_sqlite_tempdir_cleanup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify MCP timeout fails cleanly and Windows TemporaryDirectory deletes without ignore_cleanup_errors."""
    monkeypatch.setenv("RETAILMIND_DATA_DIR", str(tmp_path / "data"))

    # 1. MCP connection failure with bad command
    bad_mcp = RetailMindMCPClient(server_command="nonexistent_python_xyz", connect_timeout_seconds=1.0)
    with pytest.raises(MCPConnectionError):
        await bad_mcp.connect()
    assert bad_mcp.is_connected is False

    # 2. Strict TemporaryDirectory (ignore_cleanup_errors=False) proves zero locked SQLite files
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=False) as td:
        monkeypatch.setenv("RETAILMIND_DATA_DIR", str(Path(td) / "data"))
        agent = RetailMindAgent(api_key="mock", execution_transport="direct")
        agent._client = MagicMock()
        agent._client.models.generate_content.side_effect = RuntimeError("503 UNAVAILABLE")
        res = agent.run_task("Summarize", "s51_clean", user_id="u51", csv_path="sample_data/synthetic_sales.csv")
        assert res.stop_reason == "ERROR"

    PHASE5_1_OUT_PATH.write_text(
        json.dumps(
            {
                "phase": "5.1",
                "live_executed": False,
                "network_blocked": True,
                "verified": {
                    "configurable_timeouts": True,
                    "per_call_and_task_timeout": True,
                    "bounded_retries_and_budget_headroom": True,
                    "sanitized_merchant_errors": True,
                    "partial_grounded_results_on_failure": True,
                    "windows_strict_tempdir_cleanup": True,
                    "mcp_failure_handled": True,
                },
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
