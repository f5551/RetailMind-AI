"""Server-side atomic SQLite quota, concurrency, and rate-limit guard for Public Demo."""

from __future__ import annotations

import os
import sqlite3
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from src.retailmind.config import settings


class QuotaExceededError(RuntimeError):
    """Raised when server-side shared budget, session cap, concurrency, or rate limit is reached (or guard fails closed)."""

    def __init__(self, reason_code: str, message: str) -> None:
        self.reason_code = reason_code
        super().__init__(message)


def _utc_day(now_ts: Optional[float] = None) -> str:
    dt = datetime.fromtimestamp(now_ts, tz=timezone.utc) if now_ts is not None else datetime.now(timezone.utc)
    return dt.strftime("%Y-%m-%d")


class PublicDemoQuotaGuard:
    """Atomic, persistent SQLite guard shared across sessions and processes on the host."""

    def __init__(
        self,
        db_path: Optional[Path] = None,
        daily_budget_usd: Optional[float] = None,
        max_tasks_per_session_day: Optional[int] = None,
        max_concurrent_tasks: Optional[int] = None,
        rate_limit_window_seconds: Optional[int] = None,
        rate_limit_max_requests: Optional[int] = None,
        active_task_ttl_seconds: Optional[int] = None,
    ) -> None:
        self.db_path = Path(db_path) if db_path is not None else settings.quota_db_path
        self.daily_budget_usd = (
            daily_budget_usd
            if daily_budget_usd is not None
            else float(os.getenv("PUBLIC_DEMO_DAILY_BUDGET_USD", str(settings.public_demo_daily_budget_usd)))
        )
        self.max_tasks_per_session_day = (
            max_tasks_per_session_day
            if max_tasks_per_session_day is not None
            else int(os.getenv("PUBLIC_DEMO_MAX_TASKS_PER_SESSION_DAY", str(settings.public_demo_max_tasks_per_session_day)))
        )
        self.max_concurrent_tasks = (
            max_concurrent_tasks
            if max_concurrent_tasks is not None
            else int(os.getenv("PUBLIC_DEMO_MAX_CONCURRENT_TASKS", str(settings.public_demo_max_concurrent_tasks)))
        )
        self.rate_limit_window_seconds = (
            rate_limit_window_seconds
            if rate_limit_window_seconds is not None
            else int(os.getenv("PUBLIC_DEMO_RATE_LIMIT_WINDOW_SECONDS", str(settings.public_demo_rate_limit_window_seconds)))
        )
        self.rate_limit_max_requests = (
            rate_limit_max_requests
            if rate_limit_max_requests is not None
            else int(os.getenv("PUBLIC_DEMO_RATE_LIMIT_MAX_REQUESTS", str(settings.public_demo_rate_limit_max_requests)))
        )
        self.active_task_ttl_seconds = (
            active_task_ttl_seconds
            if active_task_ttl_seconds is not None
            else int(os.getenv("PUBLIC_DEMO_ACTIVE_TASK_TTL_SECONDS", str(settings.public_demo_active_task_ttl_seconds)))
        )
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db_path), timeout=15.0, isolation_level=None)
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA busy_timeout=15000;")
        return conn

    def _init_schema(self) -> None:
        conn = self._connect()
        try:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS daily_budget_state (
                    utc_day TEXT PRIMARY KEY,
                    spent_usd REAL NOT NULL DEFAULT 0.0,
                    reserved_usd REAL NOT NULL DEFAULT 0.0
                );
                CREATE TABLE IF NOT EXISTS session_daily_tasks (
                    utc_day TEXT NOT NULL,
                    session_id TEXT NOT NULL,
                    tasks_count INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (utc_day, session_id)
                );
                CREATE TABLE IF NOT EXISTS active_tasks (
                    task_id TEXT PRIMARY KEY,
                    session_id TEXT NOT NULL,
                    started_at REAL NOT NULL,
                    expires_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS call_reservations (
                    reservation_id TEXT PRIMARY KEY,
                    task_id TEXT NOT NULL,
                    utc_day TEXT NOT NULL,
                    reserved_usd REAL NOT NULL,
                    created_at REAL NOT NULL,
                    expires_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS rate_limit_events (
                    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    created_at REAL NOT NULL
                );
                """
            )
        finally:
            conn.close()

    def _ensure_day_row(self, conn: sqlite3.Connection, day_str: str) -> None:
        conn.execute(
            "INSERT OR IGNORE INTO daily_budget_state (utc_day, spent_usd, reserved_usd) VALUES (?, 0.0, 0.0);",
            (day_str,),
        )

    def _prune_stale_only(self, conn: sqlite3.Connection, now_ts: float) -> None:
        # Only remove tasks whose TTL (> task_timeout) has genuinely expired; never release active background tasks early.
        conn.execute("DELETE FROM active_tasks WHERE expires_at < ?;", (now_ts,))
        # Move any truly expired stale call reservations conservatively into spent_usd
        stale_res = conn.execute(
            "SELECT reservation_id, utc_day, reserved_usd FROM call_reservations WHERE expires_at < ?;",
            (now_ts,),
        ).fetchall()
        for res_id, day_str, res_usd in stale_res:
            self._ensure_day_row(conn, day_str)
            conn.execute(
                "UPDATE daily_budget_state SET reserved_usd = MAX(0.0, reserved_usd - ?), spent_usd = spent_usd + ? WHERE utc_day = ?;",
                (res_usd, res_usd, day_str),
            )
            conn.execute("DELETE FROM call_reservations WHERE reservation_id = ?;", (res_id,))

    def begin_task(self, task_id: str, session_id: str, worst_case_call_usd: float, now_ts: Optional[float] = None) -> None:
        ts = now_ts if now_ts is not None else time.time()
        day_str = _utc_day(ts)
        try:
            conn = self._connect()
        except Exception as exc:
            raise QuotaExceededError("QUOTA_GUARD_UNAVAILABLE", f"Quota guard unavailable: {exc}") from exc

        try:
            conn.execute("BEGIN IMMEDIATE;")
            self._prune_stale_only(conn, ts)
            self._ensure_day_row(conn, day_str)

            row_b = conn.execute(
                "SELECT spent_usd, reserved_usd FROM daily_budget_state WHERE utc_day = ?;",
                (day_str,),
            ).fetchone()
            spent = float(row_b[0]) if row_b else 0.0
            reserved = float(row_b[1]) if row_b else 0.0
            if (spent + reserved + worst_case_call_usd) > (self.daily_budget_usd + 1e-9):
                conn.execute("ROLLBACK;")
                raise QuotaExceededError("DAILY_BUDGET_EXHAUSTED", f"Shared daily budget limit (${self.daily_budget_usd:.2f}) reached.")

            row_c = conn.execute("SELECT COUNT(*) FROM active_tasks;").fetchone()
            active_cnt = int(row_c[0]) if row_c else 0
            if active_cnt >= self.max_concurrent_tasks:
                conn.execute("ROLLBACK;")
                raise QuotaExceededError("CONCURRENCY_LIMIT_REACHED", f"Server concurrent task limit ({self.max_concurrent_tasks}) reached.")

            row_s = conn.execute(
                "SELECT tasks_count FROM session_daily_tasks WHERE utc_day = ? AND session_id = ?;",
                (day_str, session_id),
            ).fetchone()
            sess_cnt = int(row_s[0]) if row_s else 0
            if sess_cnt >= self.max_tasks_per_session_day:
                conn.execute("ROLLBACK;")
                raise QuotaExceededError("SESSION_DAILY_LIMIT_REACHED", f"Session daily task limit ({self.max_tasks_per_session_day}) reached.")

            conn.execute(
                "INSERT INTO active_tasks (task_id, session_id, started_at, expires_at) VALUES (?, ?, ?, ?);",
                (task_id, session_id, ts, ts + self.active_task_ttl_seconds),
            )
            conn.execute(
                """
                INSERT INTO session_daily_tasks (utc_day, session_id, tasks_count) VALUES (?, ?, 1)
                ON CONFLICT(utc_day, session_id) DO UPDATE SET tasks_count = tasks_count + 1;
                """,
                (day_str, session_id),
            )
            conn.execute("COMMIT;")
        except QuotaExceededError:
            raise
        except Exception as exc:
            try:
                conn.execute("ROLLBACK;")
            except Exception:
                pass
            raise QuotaExceededError("QUOTA_GUARD_UNAVAILABLE", f"Quota guard failure: {exc}") from exc
        finally:
            conn.close()

    def reserve_call(self, task_id: str, worst_case_call_usd: float, now_ts: Optional[float] = None) -> str:
        ts = now_ts if now_ts is not None else time.time()
        day_str = _utc_day(ts)
        res_id = f"res_{uuid.uuid4().hex[:12]}"
        try:
            conn = self._connect()
        except Exception as exc:
            raise QuotaExceededError("QUOTA_GUARD_UNAVAILABLE", f"Quota guard unavailable: {exc}") from exc

        try:
            conn.execute("BEGIN IMMEDIATE;")
            self._prune_stale_only(conn, ts)
            self._ensure_day_row(conn, day_str)

            if self.rate_limit_window_seconds > 0 and self.rate_limit_max_requests > 0:
                cutoff = ts - self.rate_limit_window_seconds
                conn.execute("DELETE FROM rate_limit_events WHERE created_at < ?;", (cutoff,))
                cnt_row = conn.execute("SELECT COUNT(*) FROM rate_limit_events WHERE created_at >= ?;", (cutoff,)).fetchone()
                if (int(cnt_row[0]) if cnt_row else 0) >= self.rate_limit_max_requests:
                    conn.execute("ROLLBACK;")
                    raise QuotaExceededError("RATE_LIMIT_EXCEEDED", "Short-window rate limit exceeded.")

            row_b = conn.execute(
                "SELECT spent_usd, reserved_usd FROM daily_budget_state WHERE utc_day = ?;",
                (day_str,),
            ).fetchone()
            spent = float(row_b[0]) if row_b else 0.0
            reserved = float(row_b[1]) if row_b else 0.0
            if (spent + reserved + worst_case_call_usd) > (self.daily_budget_usd + 1e-9):
                conn.execute("ROLLBACK;")
                raise QuotaExceededError("DAILY_BUDGET_EXHAUSTED", f"Shared daily budget limit (${self.daily_budget_usd:.2f}) reached.")

            conn.execute(
                "UPDATE daily_budget_state SET reserved_usd = reserved_usd + ? WHERE utc_day = ?;",
                (worst_case_call_usd, day_str),
            )
            conn.execute(
                "INSERT INTO call_reservations (reservation_id, task_id, utc_day, reserved_usd, created_at, expires_at) VALUES (?, ?, ?, ?, ?, ?);",
                (res_id, task_id, day_str, worst_case_call_usd, ts, ts + self.active_task_ttl_seconds),
            )
            conn.execute("INSERT INTO rate_limit_events (created_at) VALUES (?);", (ts,))
            conn.execute("COMMIT;")
            return res_id
        except QuotaExceededError:
            raise
        except Exception as exc:
            try:
                conn.execute("ROLLBACK;")
            except Exception:
                pass
            raise QuotaExceededError("QUOTA_GUARD_UNAVAILABLE", f"Quota guard failure: {exc}") from exc
        finally:
            conn.close()

    def settle_call(self, reservation_id: str, actual_cost_usd: Optional[float]) -> None:
        try:
            conn = self._connect()
        except Exception:
            return
        try:
            conn.execute("BEGIN IMMEDIATE;")
            row = conn.execute(
                "SELECT utc_day, reserved_usd FROM call_reservations WHERE reservation_id = ?;",
                (reservation_id,),
            ).fetchone()
            if row:
                day_str, reserved_usd = row[0], float(row[1])
                charge = float(actual_cost_usd) if actual_cost_usd is not None else reserved_usd
                conn.execute(
                    "UPDATE daily_budget_state SET reserved_usd = MAX(0.0, reserved_usd - ?), spent_usd = spent_usd + ? WHERE utc_day = ?;",
                    (reserved_usd, charge, day_str),
                )
                conn.execute("DELETE FROM call_reservations WHERE reservation_id = ?;", (reservation_id,))
            conn.execute("COMMIT;")
        except Exception:
            try:
                conn.execute("ROLLBACK;")
            except Exception:
                pass
        finally:
            conn.close()

    def end_task(self, task_id: str) -> None:
        try:
            conn = self._connect()
        except Exception:
            return
        try:
            conn.execute("BEGIN IMMEDIATE;")
            conn.execute("DELETE FROM active_tasks WHERE task_id = ?;", (task_id,))
            # Any unsettled call reservations for this task are conservatively charged to spent_usd
            leftover = conn.execute(
                "SELECT reservation_id, utc_day, reserved_usd FROM call_reservations WHERE task_id = ?;",
                (task_id,),
            ).fetchall()
            for res_id, day_str, res_usd in leftover:
                self._ensure_day_row(conn, day_str)
                conn.execute(
                    "UPDATE daily_budget_state SET reserved_usd = MAX(0.0, reserved_usd - ?), spent_usd = spent_usd + ? WHERE utc_day = ?;",
                    (res_usd, res_usd, day_str),
                )
                conn.execute("DELETE FROM call_reservations WHERE reservation_id = ?;", (res_id,))
            conn.execute("COMMIT;")
        except Exception:
            try:
                conn.execute("ROLLBACK;")
            except Exception:
                pass
        finally:
            conn.close()

    def get_day_summary(self, now_ts: Optional[float] = None) -> dict:
        day_str = _utc_day(now_ts)
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT spent_usd, reserved_usd FROM daily_budget_state WHERE utc_day = ?;",
                (day_str,),
            ).fetchone()
            active = conn.execute("SELECT COUNT(*) FROM active_tasks;").fetchone()
            return {
                "utc_day": day_str,
                "spent_usd": round(float(row[0]), 6) if row else 0.0,
                "reserved_usd": round(float(row[1]), 6) if row else 0.0,
                "active_tasks": int(active[0]) if active else 0,
            }
        finally:
            conn.close()
