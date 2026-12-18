"""Phase 5.2 — Browser Security Verification (Developer Isolation & URL Token Rejection)."""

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
PORT = 8597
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
            context = browser.new_context(viewport={"width": 1440, "height": 900})
            page = context.new_page()

            # 1. Direct URL access to ?view=audit&dev_token=forged must fail closed (403) and strip dev_token
            page.goto(f"{BASE_URL}/?view=audit&dev_token=forged_secret", wait_until="domcontentloaded", timeout=30000)
            page.locator("text=403").first.wait_for(state="visible", timeout=20000)
            body = page.locator("body").inner_text()
            assert "403" in body, f"Expected 403 Forbidden screen, got: {body[:300]}"
            assert "dev_token" not in page.url
            assert "AIzaSy" not in body

            shot = SHOTS_DIR / "phase5_2_security_403_audit.png"
            page.screenshot(path=str(shot), full_page=False)
            print("BROWSER_SECURITY_403_PASSED:", shot)
            browser.close()
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except Exception:
            proc.kill()


if __name__ == "__main__":
    main()
