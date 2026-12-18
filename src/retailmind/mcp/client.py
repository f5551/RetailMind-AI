"""RetailMind AI — Official MCP Client Adapter.

Connects to the RetailMind MCP server over stdio transport using official MCP SDK v2.
Discovers the eight approved tools, converts them to Gemini-compatible function declarations,
dispatches model tool calls via session.call_tool(), and keeps the subprocess alive
throughout the agent task lifetime.
"""

import asyncio
import json
import logging
import os
import sys
from contextlib import AsyncExitStack
from pathlib import Path
from typing import Any, Dict, List, Optional

from google.genai import types as genai_types
from mcp.client.session import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client
from src.retailmind.config import settings

logger = logging.getLogger("retailmind.mcp.client")

EXPECTED_TOOLS = {
    "inspect_dataset",
    "validate_dataset",
    "summarize_sales",
    "rank_products",
    "compare_periods",
    "detect_anomalies",
    "segment_sales",
    "analyze_data",
    "generate_report",
}


class MCPConnectionError(Exception):
    """Raised when connecting to or communicating with the MCP server fails."""
    pass


class RetailMindMCPClient:
    """Manages cross-process stdio connection to the RetailMind MCP server."""

    def __init__(
        self,
        server_command: Optional[str] = None,
        server_args: Optional[List[str]] = None,
        server_env: Optional[Dict[str, str]] = None,
        caller_user_id: str = "default_user",
        connect_timeout_seconds: Optional[float] = None,
        call_timeout_seconds: Optional[float] = None,
    ):
        self.server_command = server_command or sys.executable
        self.server_args = server_args or ["-m", "src.retailmind.mcp.server"]
        self.caller_user_id = caller_user_id
        self.connect_timeout_seconds = (
            connect_timeout_seconds if connect_timeout_seconds is not None else settings.mcp_connect_timeout_seconds
        )
        self.call_timeout_seconds = (
            call_timeout_seconds if call_timeout_seconds is not None else settings.mcp_call_timeout_seconds
        )
        env = dict(server_env or os.environ)
        if "RETAILMIND_CALLER_USER_ID" not in env:
            env["RETAILMIND_CALLER_USER_ID"] = caller_user_id
        self.server_env = env

        self._exit_stack: Optional[AsyncExitStack] = None
        self._session: Optional[ClientSession] = None
        self._discovered_tools: Dict[str, Any] = {}
        self._is_connected: bool = False

    @property
    def is_connected(self) -> bool:
        return self._is_connected and self._session is not None

    async def connect(self) -> None:
        """Establishes stdio connection, performs initialization handshake, and discovers tools."""
        if self._is_connected:
            return

        last_exc: Optional[Exception] = None
        for attempt in range(2):
            self._exit_stack = AsyncExitStack()
            try:
                params = StdioServerParameters(
                    command=self.server_command,
                    args=self.server_args,
                    env=self.server_env,
                )

                # Enter stdio transport in the current task so anyio cancel scopes stay task-aligned
                read_stream, write_stream = await self._exit_stack.enter_async_context(stdio_client(params))

                # Enter client session
                self._session = await self._exit_stack.enter_async_context(
                    ClientSession(read_stream, write_stream)
                )

                # Initialize handshake & discover tools with bounded timeout
                init_res = await asyncio.wait_for(self._session.initialize(), timeout=self.connect_timeout_seconds)
                logger.info("Connected to MCP server: %s (v%s)", init_res.server_info.name, init_res.server_info.version)

                tools_res = await asyncio.wait_for(self._session.list_tools(), timeout=self.connect_timeout_seconds)
                self._discovered_tools = {t.name: t for t in tools_res.tools}

                # Validate expected tools are registered
                missing_tools = EXPECTED_TOOLS - set(self._discovered_tools.keys())
                if missing_tools:
                    raise MCPConnectionError(f"MCP server is missing expected tools: {missing_tools}")

                self._is_connected = True
                logger.info("Discovered and validated %d MCP tools.", len(self._discovered_tools))
                return

            except Exception as exc:
                last_exc = exc
                await self.close()
                if attempt == 0:
                    logger.warning("Transient MCP connect failure (retrying once): %s", exc)
                    await asyncio.sleep(0.25)

        raise MCPConnectionError(f"Failed to connect to MCP server: {last_exc}") from last_exc

    async def close(self) -> None:
        """Closes session and terminates MCP server subprocess cleanly."""
        if self._exit_stack:
            try:
                await asyncio.wait_for(self._exit_stack.aclose(), timeout=5.0)
            except Exception as exc:
                logger.warning("Error during MCP client close: %s", exc)
            finally:
                self._exit_stack = None
                self._session = None
                self._is_connected = False
                logger.info("MCP client connection closed.")

    async def __aenter__(self) -> "RetailMindMCPClient":
        await self.connect()
        return self

    async def __aexit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        await self.close()

    def get_discovered_tools(self) -> Dict[str, Any]:
        """Returns the dictionary of discovered MCP tools."""
        return self._discovered_tools

    def get_gemini_tool_declarations(self) -> List[genai_types.FunctionDeclaration]:
        """Converts discovered MCP tools into valid Gemini FunctionDeclaration objects."""
        if not self._is_connected or not self._discovered_tools:
            raise RuntimeError("MCP client must be connected before extracting tool declarations.")

        from src.retailmind.tools.registry import get_gemini_tool_declarations as get_vetted_declarations

        vetted_map = {d["name"]: d for d in get_vetted_declarations()}
        declarations: List[genai_types.FunctionDeclaration] = []

        for name, tool in self._discovered_tools.items():
            if name in vetted_map:
                v_def = dict(vetted_map[name])
                params = dict(v_def["parameters"])
                if "properties" in params:
                    clean_props = {k: v for k, v in params["properties"].items() if k not in ("caller_user_id", "auth_ticket")}
                    clean_req = [r for r in params.get("required", []) if r not in ("caller_user_id", "auth_ticket")]
                    params = dict(params, properties=clean_props, required=clean_req)
                decl = genai_types.FunctionDeclaration(
                    name=tool.name,
                    description=tool.description or v_def["description"],
                    parameters=params,
                )
            else:
                schema = tool.input_schema or {"type": "object", "properties": {}}
                cleaned_schema = self._clean_schema_for_gemini(schema)
                if "properties" in cleaned_schema:
                    cleaned_schema["properties"] = {k: v for k, v in cleaned_schema["properties"].items() if k not in ("caller_user_id", "auth_ticket")}
                decl = genai_types.FunctionDeclaration(
                    name=tool.name,
                    description=tool.description or "",
                    parameters=cleaned_schema,
                )
            declarations.append(decl)

        return declarations

    @staticmethod
    def _clean_schema_for_gemini(schema: Dict[str, Any]) -> Dict[str, Any]:
        """Recursively sanitizes JSON schema for strict Google Gemini API compatibility."""
        cleaned: Dict[str, Any] = {}
        for k, v in schema.items():
            if k in ("title", "$defs", "definitions", "default", "additionalProperties", "additional_properties"):
                continue
            if k == "type":
                cleaned["type"] = v.upper() if isinstance(v, str) else v
            elif k == "properties" and isinstance(v, dict):
                cleaned["properties"] = {}
                for prop_name, prop_def in v.items():
                    if isinstance(prop_def, dict):
                        cleaned["properties"][prop_name] = RetailMindMCPClient._clean_schema_for_gemini(prop_def)
                    else:
                        cleaned["properties"][prop_name] = prop_def
            elif k == "required" and isinstance(v, list):
                cleaned["required"] = v
            elif k == "items" and isinstance(v, dict):
                cleaned["items"] = RetailMindMCPClient._clean_schema_for_gemini(v)
            elif k == "description" and isinstance(v, str):
                cleaned["description"] = v
            elif k == "enum" and isinstance(v, list):
                cleaned["enum"] = v

        if cleaned.get("type") in ("OBJECT", "object") and "properties" not in cleaned:
            cleaned["properties"] = {}
        return cleaned

    async def call_tool(self, name: str, arguments: Dict[str, Any]) -> Dict[str, Any]:
        """Executes a tool call via the connected MCP server session."""
        if not self._is_connected or not self._session:
            raise MCPConnectionError("Cannot call tool: MCP client is not connected.")

        if name not in self._discovered_tools:
            raise ValueError(f"Tool '{name}' is not registered on the MCP server.")

        args = dict(arguments)
        if "caller_user_id" not in args and self.caller_user_id:
            args["caller_user_id"] = self.caller_user_id

        try:
            call_res = await asyncio.wait_for(
                self._session.call_tool(name=name, arguments=args),
                timeout=self.call_timeout_seconds,
            )

            if call_res.is_error:
                error_text = "Tool reported error."
                if call_res.content and hasattr(call_res.content[0], "text"):
                    error_text = call_res.content[0].text
                return {"status": "error", "message": error_text, "tool": name}

            if call_res.content and hasattr(call_res.content[0], "text"):
                raw_text = call_res.content[0].text
                try:
                    return json.loads(raw_text)
                except Exception:
                    return {"status": "success", "text": raw_text}

            if call_res.structured_content:
                return call_res.structured_content

            return {"status": "success", "result": str(call_res)}

        except Exception as exc:
            logger.error("MCP tool execution error for '%s': %s", name, exc)
            return {
                "status": "error",
                "message": f"MCP execution error for tool '{name}': {str(exc)}",
                "tool": name,
            }
