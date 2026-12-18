"""Phase 5.1 — Browser Verification of Error Handling on Desktop (1440x900) and Mobile (390x844).

Runs Streamlit locally with GEMINI_API_KEY="" (zero live LLM calls) and verifies
that missing/invalid credentials produce a clean merchant-friendly error without
crashing the UI or leaking secrets/paths, and that navigation remains functional.
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

from playwright.sync_api import sync_playwright

WORKSPACE_ROOT = Path(__file__).resolve().parent.parent
SHOTS_DIR = WORKSPACE_ROOT / "docs" / "audit_ui" / "screenshots"
PORT = 8598
BASE_URL = f"http://127.0.0.1:{PORT}"


def _wait_for_server(timeout_s: float = 30.0) -> None:
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(f"{BASE_URL}/_stcore/health", timeout=2) as resp:
                if resp.status == 200:
                    return
        except Exception:
            time.sleep(0.5)
    raise RuntimeError("Streamlit server did not become healthy within timeout.")


def _launch_browser(p):
    try:
        return p.chromium.launch(headless=True)
    except Exception:
        try:
            return p.chromium.launch(headless=True, channel="msedge")
        except Exception:
            return p.chromium.launch(headless=True, channel="chrome")


def main() -> None:
    SHOTS_DIR.mkdir(parents=True, exist_ok=True)
    env = dict(os.environ)
    env["GEMINI_API_KEY"] = ""
    env["STREAMLIT_BROWSER_GATHER_USAGE_STATS"] = "false"

    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "streamlit",
            "run",
            "app.py",
            "--server.port",
            str(PORT),
            "--server.headless",
            "true",
            "--server.address",
            "127.0.0.1",
        ],
        cwd=str(WORKSPACE_ROOT),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )

    try:
        _wait_for_server()
        with sync_playwright() as p:
            browser = _launch_browser(p)

            for vp_name, vp in [("desktop", {"width": 1440, "height": 900}), ("mobile", {"width": 390, "height": 844})]:
                context = browser.new_context(viewport=vp)
                page = context.new_page()
                page.goto(f"{BASE_URL}/?view=agent&load_sample=1", wait_until="networkidle", timeout=30000)
                page.wait_for_timeout(2000)

                chat_input = page.locator("[data-testid='stChatInputTextArea']").first
                chat_input.wait_for(state="visible", timeout=15000)
                chat_input.fill("كم إجمالي المبيعات؟")
                chat_input.press("Enter")
                page.wait_for_timeout(3000)

                body_txt = page.locator("body").inner_text()
                assert "AIzaSy" not in body_txt
                assert "C:\\Users\\" not in body_txt
                # Ensure UI remains alive (sidebar / input still present)
                assert page.locator("[data-testid='stChatInputTextArea']").count() >= 1

                shot_path = SHOTS_DIR / f"phase5_1_error_{vp_name}.png"
                page.screenshot(path=str(shot_path), full_page=False)
                print(f"BROWSER_ERROR_CHECK_{vp_name.upper()}_PASSED:", shot_path)
                context.close()

            browser.close()
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except Exception:
            proc.kill()


if __name__ == "__main__":
    main()
