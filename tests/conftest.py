"""Global pytest isolation for RetailMind AI tests.

Automatically isolates RETAILMIND_DATA_DIR (SQLite memory, quota_guard.db, auth.db, snapshots, and reports)
per test into pytest tmp_path without disabling any security, budget, or quota protections.
"""

import pytest

from src.retailmind.agent.auth_service import AuthorizationService
from src.retailmind.data.loader import DatasetManager


def _reset_auth_singleton() -> None:
    inst = AuthorizationService._default_instance
    if inst is not None and getattr(inst, "_conn", None) is not None:
        try:
            inst._conn.close()
        except Exception:
            pass
    AuthorizationService._default_instance = None


@pytest.fixture(autouse=True)
def isolate_retailmind_test_state(tmp_path, monkeypatch):
    """Isolates test storage, auth DB, quota DB, and in-memory sessions per test."""
    test_data_dir = tmp_path / "rm_test_data"
    test_data_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("RETAILMIND_DATA_DIR", str(test_data_dir))
    monkeypatch.setenv("RETAILMIND_ENV", "testing")
    DatasetManager._sessions.clear()
    _reset_auth_singleton()
    yield
    DatasetManager._sessions.clear()
    _reset_auth_singleton()
