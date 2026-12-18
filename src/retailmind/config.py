"""RetailMind AI — Configuration and Runtime Settings."""

import os
from dataclasses import dataclass
from pathlib import Path

# Inject Windows native SSL certificates to resolve Python SSL verification on Windows
try:
    import truststore
    truststore.inject_into_ssl()
except Exception:
    pass

from dotenv import load_dotenv

# Load local .env if present
load_dotenv()

WORKSPACE_ROOT = Path(__file__).resolve().parent.parent.parent


@dataclass(frozen=True)
class Settings:
    """Immutable project configuration settings."""

    # Gemini LLM Settings (verified active model)
    gemini_api_key: str = os.getenv("GEMINI_API_KEY", "")
    gemini_model: str = os.getenv("GEMINI_MODEL", "gemini-3.1-flash-lite")

    # Agent Loop Guardrails
    max_turns: int = int(os.getenv("MAX_TURNS", "8"))
    budget_per_task_usd: float = float(os.getenv("BUDGET_PER_TASK_USD", "0.10"))
    permission_policy: str = os.getenv("PERMISSION_POLICY", "ask_on_write")

    # Operational Timeouts & Bounded Retries
    llm_call_timeout_seconds: float = float(os.getenv("LLM_CALL_TIMEOUT_SECONDS", "30.0"))
    task_timeout_seconds: float = float(os.getenv("TASK_TIMEOUT_SECONDS", "120.0"))
    mcp_connect_timeout_seconds: float = float(os.getenv("MCP_CONNECT_TIMEOUT_SECONDS", "15.0"))
    mcp_call_timeout_seconds: float = float(os.getenv("MCP_CALL_TIMEOUT_SECONDS", "30.0"))
    llm_max_retries: int = int(os.getenv("LLM_MAX_RETRIES", "2"))
    estimated_worst_case_call_usd: float = float(os.getenv("ESTIMATED_WORST_CASE_CALL_USD", "0.0040"))

    # Server-Side Public Demo Shared Quota & Concurrency Guardrails
    public_demo_daily_budget_usd: float = float(os.getenv("PUBLIC_DEMO_DAILY_BUDGET_USD", "0.50"))
    public_demo_max_tasks_per_session_day: int = int(os.getenv("PUBLIC_DEMO_MAX_TASKS_PER_SESSION_DAY", "10"))
    public_demo_max_concurrent_tasks: int = int(os.getenv("PUBLIC_DEMO_MAX_CONCURRENT_TASKS", "3"))
    public_demo_rate_limit_window_seconds: int = int(os.getenv("PUBLIC_DEMO_RATE_LIMIT_WINDOW_SECONDS", "10"))
    public_demo_rate_limit_max_requests: int = int(os.getenv("PUBLIC_DEMO_RATE_LIMIT_MAX_REQUESTS", "30"))
    public_demo_active_task_ttl_seconds: int = int(os.getenv("PUBLIC_DEMO_ACTIVE_TASK_TTL_SECONDS", "180"))

    # Pricing (Official Gemini API Standard paid-tier reference rates per 1M tokens)
    # Source: https://ai.google.dev/gemini-api/docs/pricing (Verified: 2026-11-03)
    # Input: $0.25 / 1M, Output (including thinking): $1.50 / 1M, Cached prompt: $0.025 / 1M
    usd_per_million_input_tokens: float = 0.25
    usd_per_million_output_tokens: float = 1.50
    usd_per_million_cached_tokens: float = 0.025

    # Paths
    workspace_root: Path = WORKSPACE_ROOT
    traces_dir: Path = WORKSPACE_ROOT / "traces"
    sample_data_dir: Path = WORKSPACE_ROOT / "sample_data"

    @property
    def data_dir(self) -> Path:
        custom = os.getenv("RETAILMIND_DATA_DIR")
        return Path(custom).resolve() if custom else (self.workspace_root / "data").resolve()

    @property
    def reports_dir(self) -> Path:
        custom_reports = os.getenv("RETAILMIND_REPORTS_DIR")
        if custom_reports:
            return Path(custom_reports).resolve()
        custom_data = os.getenv("RETAILMIND_DATA_DIR")
        if custom_data:
            return (Path(custom_data) / "reports").resolve()
        return (self.workspace_root / "reports").resolve()

    @property
    def sqlite_db_path(self) -> Path:
        custom = os.getenv("RETAILMIND_DATA_DIR")
        base = Path(custom).resolve() if custom else (self.workspace_root / "data").resolve()
        return base / os.getenv("SQLITE_DB_NAME", "retailmind.db")

    @property
    def quota_db_path(self) -> Path:
        custom = os.getenv("RETAILMIND_DATA_DIR")
        base = Path(custom).resolve() if custom else (self.workspace_root / "data").resolve()
        return base / "quota_guard.db"


settings = Settings()
