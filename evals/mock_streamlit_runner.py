"""Test-only Streamlit launcher for Phase 5.3 UX Audit.

Patches ONLY `google.genai.Client` inside the test process so `RetailMindAgent`
and the real MCP stdio server/tools execute end-to-end without calling the live
Gemini API. Never imported by production code.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

WORKSPACE_ROOT = Path(__file__).resolve().parent.parent
if str(WORKSPACE_ROOT) not in sys.path:
    sys.path.insert(0, str(WORKSPACE_ROOT))

import google.genai as genai


def _make_usage(prompt_tokens: int = 120, output_tokens: int = 60):
    return SimpleNamespace(
        prompt_token_count=prompt_tokens,
        candidates_token_count=output_tokens,
        cached_content_token_count=0,
        thoughts_token_count=0,
        tool_use_prompt_token_count=0,
        total_token_count=prompt_tokens + output_tokens,
    )


def _make_fn_call_response(name: str, args: dict):
    fc = SimpleNamespace(name=name, args=args)
    part = SimpleNamespace(text=None, function_call=fc)
    cand = SimpleNamespace(content=SimpleNamespace(role="model", parts=[part]))
    return SimpleNamespace(candidates=[cand], function_calls=[fc], text=None, usage_metadata=_make_usage(140, 35))


def _make_text_response(text: str):
    part = SimpleNamespace(text=text, function_call=None)
    cand = SimpleNamespace(content=SimpleNamespace(role="model", parts=[part]))
    return SimpleNamespace(candidates=[cand], function_calls=None, text=text, usage_metadata=_make_usage(180, 75))


class _TestMockModels:
    def generate_content(self, model: str, contents, config=None):
        if isinstance(contents, list) and contents and hasattr(contents[0], "parts") and contents[0].parts:
            first_msg = getattr(contents[0].parts[0], "text", None) or str(contents[0])
        else:
            first_msg = str(contents[0]) if isinstance(contents, list) and contents else str(contents)
        current_query = first_msg.strip().splitlines()[-1] if first_msg.strip() else first_msg
        if "__SIMULATE_TIMEOUT__" in first_msg:
            raise TimeoutError("Simulated test-environment request timed out after 30s")

        has_tool_response = isinstance(contents, list) and len(contents) >= 3

        if not has_tool_response:
            if "فبراير" in current_query or "February" in current_query:
                return _make_fn_call_response(
                    "summarize_sales",
                    {"start_date": "2026-02-01", "end_date": "2026-02-28"},
                )
            return _make_fn_call_response("summarize_sales", {})

        # Turn 2: return grounded answer matching observed tool result
        if "فبراير" in current_query or "February" in current_query:
            if "English" in first_msg or ("February" in current_query and "فبراير" not in current_query):
                return _make_text_response(
                    "In February 2026, net revenue was $1,590.00 across 7 orders (48 net units), with gross profit of $836.00 (52.58% margin)."
                )
            return _make_text_response(
                "في شهر فبراير 2026، بلغت المبيعات الصافية $1,590.00 عبر 7 طلبات (48 وحدة)، وبلغ إجمالي الربح $836.00 بهامش 52.58%."
            )

        if "English" in first_msg and "كم" not in current_query:
            return _make_text_response(
                "Total net revenue is $2,945.00 across 15 orders (87 net units), and gross profit is $1,525.50 (51.8% margin)."
            )
        return _make_text_response(
            "بلغ إجمالي المبيعات الصافية $2,945.00 عبر 15 طلبًا (87 وحدة)، وإجمالي الربح $1,525.50 بهامش ربح 51.8%."
        )


class _TestMockGenAIClient:
    def __init__(self, *args, **kwargs):
        self.models = _TestMockModels()


def main() -> None:
    os.environ["GEMINI_API_KEY"] = "test-mock-key-offline-only"
    from src.retailmind.config import settings
    object.__setattr__(settings, "gemini_api_key", "test-mock-key-offline-only")
    with patch.object(genai, "Client", _TestMockGenAIClient):
        from streamlit.web import cli as stcli

        sys.argv = [
            "streamlit",
            "run",
            "app.py",
            "--server.port",
            os.environ.get("RETAILMIND_TEST_PORT", "8596"),
            "--server.headless",
            "true",
            "--server.address",
            "127.0.0.1",
        ]
        sys.exit(stcli.main())


if __name__ == "__main__":
    main()
