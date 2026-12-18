"""Phase 5.5.3 — Browser Verification of Public Demo Quota Messages (AR/EN, Desktop & Mobile)."""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

from playwright.sync_api import sync_playwright

WORKSPACE_ROOT = Path(__file__).resolve().parent.parent
SHOTS_DIR = WORKSPACE_ROOT / "docs" / "audit_ui" / "screenshots"
PORT = 8598
BASE_URL = f"http://127.0.0.1:{PORT}"


def _wait_for_server(timeout_s: float = 35.0) -> None:
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(f"{BASE_URL}/_stcore/health", timeout=2) as resp:
                if resp.status == 200:
                    return
        except Exception:
            time.sleep(0.5)
    raise RuntimeError("Streamlit test server did not become healthy within timeout.")


def _launch_browser(p):
    for kwargs in ({}, {"channel": "msedge"}, {"channel": "chrome"}):
        try:
            return p.chromium.launch(headless=True, **kwargs)
        except Exception:
            continue
    raise RuntimeError("No browser available.")


def main() -> None:
    SHOTS_DIR.mkdir(parents=True, exist_ok=True)
    tmp_dir = Path(tempfile.mkdtemp(prefix="retailmind_p553_"))
    env = dict(os.environ)
    env["RETAILMIND_DATA_DIR"] = str(tmp_dir)
    env["RETAILMIND_TEST_PORT"] = str(PORT)
    env["PUBLIC_DEMO_MAX_TASKS_PER_SESSION_DAY"] = "1"
    env["STREAMLIT_BROWSER_GATHER_USAGE_STATS"] = "false"
    env["GEMINI_API_KEY"] = "test-mock-key-offline-only"

    log_f = open(tmp_dir / "server.log", "w", encoding="utf-8")
    proc = subprocess.Popen(
        [sys.executable, str(WORKSPACE_ROOT / "evals" / "mock_streamlit_runner.py")],
        cwd=str(WORKSPACE_ROOT),
        env=env,
        stdout=log_f,
        stderr=subprocess.STDOUT,
    )

    try:
        _wait_for_server()
        with sync_playwright() as p:
            browser = _launch_browser(p)
            ctx = browser.new_context(viewport={"width": 1440, "height": 900})
            page = ctx.new_page()

            # 1. Open AI Agent with sample dataset
            page.goto(f"{BASE_URL}/?view=agent&load_sample=1", wait_until="domcontentloaded", timeout=30000)
            chat_in = page.locator('[data-testid="stChatInputTextArea"]').first
            chat_in.wait_for(state="visible", timeout=25000)

            # First task succeeds (limit = 1)
            chat_in.fill("كم بلغت المبيعات والأرباح؟")
            chat_in.press("Enter")
            page.locator("text=2,945.00").first.wait_for(state="visible", timeout=30000)
            page.wait_for_timeout(800)

            # Second task hits SESSION_DAILY_LIMIT_REACHED in Arabic
            chat_in = page.locator('[data-testid="stChatInputTextArea"]').first
            chat_in.fill("كم بلغت المبيعات والأرباح؟")
            chat_in.press("Enter")
            page.locator("text=SESSION_DAILY_LIMIT_REACHED").first.wait_for(state="visible", timeout=20000)
            page.wait_for_timeout(600)
            assert "لوحة المؤشرات" in page.locator("body").inner_text()
            page.screenshot(path=str(SHOTS_DIR / "phase5_5_3_quota_ar_desktop.png"), full_page=False)

            # Verify English message on Mobile 390px
            page.locator('button:has-text("English")').first.click()
            page.wait_for_timeout(1500)
            page.set_viewport_size({"width": 390, "height": 844})
            page.wait_for_timeout(800)
            chat_in = page.locator('[data-testid="stChatInputTextArea"]').first
            chat_in.fill("What is total revenue?")
            chat_in.press("Enter")
            page.locator("text=Public demo usage limit reached").first.wait_for(state="visible", timeout=20000)
            page.wait_for_timeout(600)
            assert "Dashboard" in page.locator("body").inner_text()
            page.screenshot(path=str(SHOTS_DIR / "phase5_5_3_quota_en_mobile.png"), full_page=False)

            # Verify Dashboard still works normally after quota reached
            page.goto(f"{BASE_URL}/?view=overview&load_sample=1", wait_until="domcontentloaded", timeout=30000)
            page.locator("text=2,945.00").first.wait_for(state="visible", timeout=20000)

            ctx.close()
            browser.close()
        print("PHASE_5_5_3_QUOTA_BROWSER_PASSED")
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except Exception:
            proc.kill()
        log_f.close()


if __name__ == "__main__":
    main()
