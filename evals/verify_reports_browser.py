"""Phase 4.5 — Browser Verification of Report Preview, Approval, and Download Flow.

Runs Streamlit locally with GEMINI_API_KEY="" (zero live LLM calls) and verifies
the UI report flow in Chromium via Playwright without altering UI design.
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
PORT = 8599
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


def main() -> None:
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
            try:
                browser = p.chromium.launch(headless=True)
            except Exception:
                try:
                    browser = p.chromium.launch(headless=True, channel="msedge")
                except Exception:
                    browser = p.chromium.launch(headless=True, channel="chrome")
            context = browser.new_context(viewport={"width": 1440, "height": 900}, accept_downloads=True)
            page = context.new_page()

            # Open Reports view with sample dataset loaded via ?view=reports&load_sample=1
            page.goto(f"{BASE_URL}/?view=reports&load_sample=1", wait_until="networkidle", timeout=30000)
            page.wait_for_timeout(2500)

            # Click "Prepare Report Preview" button (Arabic: معاينة تقرير المبيعات / English: Prepare Report Preview)
            prep_btn = page.locator("button:has-text('معاينة تقرير المبيعات'), button:has-text('Prepare Report Preview')").first
            prep_btn.wait_for(state="visible", timeout=15000)
            prep_btn.click()
            page.wait_for_timeout(1500)

            # Verify preview card renders with verified revenue ($2,945.00)
            body_text = page.locator("body").inner_text()
            assert "2,945.00" in body_text, "Report preview did not display verified revenue $2,945.00"

            # Click Approve button (اعتماد وتوليد / Approve & Generate)
            app_btn = page.locator("button:has-text('اعتماد'), button:has-text('Approve')").first
            app_btn.wait_for(state="visible", timeout=15000)
            app_btn.click()
            page.wait_for_timeout(4000)

            # Verify download button appears and triggers real download
            dl_btn = page.locator("button:has-text('تنزيل'), button:has-text('Download')").first
            dl_btn.wait_for(state="visible", timeout=15000)
            with page.expect_download(timeout=15000) as dl_info:
                dl_btn.click()
            download = dl_info.value
            dl_path = download.path()
            assert dl_path is not None
            dl_content = Path(dl_path).read_text(encoding="utf-8")
            assert "$2,945.00" in dl_content
            assert "$1,525.50" in dl_content
            assert "Currency: USD" in dl_content
            print("PLAYWRIGHT_REPORT_FLOW_PASSED:", download.suggested_filename, len(dl_content))

            browser.close()
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except Exception:
            proc.kill()


if __name__ == "__main__":
    main()
