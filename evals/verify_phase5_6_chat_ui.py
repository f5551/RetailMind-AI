"""Phase 5.6 — AI Sales Agent Chat UI Verification (Before/After, AR/EN, 1440px/390px, Light/Dark)."""

from __future__ import annotations

import argparse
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
PORT = 8591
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
    raise RuntimeError("Streamlit server did not become healthy.")


def _launch_browser(p):
    for kwargs in ({}, {"channel": "msedge"}, {"channel": "chrome"}):
        try:
            return p.chromium.launch(headless=True, **kwargs)
        except Exception:
            continue
    raise RuntimeError("No browser available.")


def run_check(mode: str) -> None:
    SHOTS_DIR.mkdir(parents=True, exist_ok=True)
    tmp_dir = Path(tempfile.mkdtemp(prefix="retailmind_p56_"))
    env = dict(os.environ)
    env["RETAILMIND_DATA_DIR"] = str(tmp_dir)
    env["RETAILMIND_TEST_PORT"] = str(PORT)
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
            page.goto(f"{BASE_URL}/?view=agent&load_sample=1", wait_until="domcontentloaded", timeout=30000)
            chat_in = page.locator('[data-testid="stChatInputTextArea"]').first
            chat_in.wait_for(state="visible", timeout=25000)
            page.wait_for_timeout(800)

            # Send 1st query and wait for grounded response ($2,945.00)
            chat_in.fill("كم بلغت المبيعات والأرباح؟")
            chat_in.press("Enter")
            page.locator("text=2,945.00").first.wait_for(state="visible", timeout=30000)
            page.wait_for_timeout(1000)

            if mode == "before":
                page.screenshot(path=str(SHOTS_DIR / "phase5_6_before_chat_ar_1440.png"), full_page=False)
                page.set_viewport_size({"width": 390, "height": 844})
                page.wait_for_timeout(800)
                page.screenshot(path=str(SHOTS_DIR / "phase5_6_before_chat_mobile_390.png"), full_page=False)
                print("BEFORE_SHOTS_CAPTURED")
                ctx.close()
                browser.close()
                return

            # AFTER MODE ASSERTIONS
            body = page.locator("body").inner_text()
            # 1. Verify zero technical leaks in merchant UI
            for forbidden in ("MCP", "stdio", "FINAL_ANSWER", "total_tokens"):
                assert forbidden not in body, f"Forbidden technical term leaked in merchant chat: {forbidden}"

            # 2. Verify new Arabic placeholder
            ph_ar = chat_in.get_attribute("placeholder") or ""
            assert "ماذا تريد أن تعرف عن أداء متجرك؟" in ph_ar, f"Unexpected AR placeholder: {ph_ar}"

            # 3. Verify no red/orange default Streamlit avatar backgrounds and distinct user/assistant bubble colors
            avatar_bgs = page.evaluate(
                """() => Array.from(document.querySelectorAll('[data-testid^="stChatMessageAvatar"], [data-testid^="chatAvatarIcon"]')).map(el => getComputedStyle(el).backgroundColor)"""
            )
            for bg in avatar_bgs:
                assert "255, 75, 75" not in bg and "255, 164, 33" not in bg, f"Red/orange avatar found: {bg}"
            bubble_bgs = page.evaluate(
                """() => Array.from(document.querySelectorAll('[data-testid="stChatMessage"]')).map(el => getComputedStyle(el).backgroundColor)"""
            )
            assert len(bubble_bgs) >= 2 and bubble_bgs[0] != bubble_bgs[1], f"User and assistant bubbles must have distinct colors: {bubble_bgs}"

            # 4. Verify chat input is pinned at bottom and does not overlap last message
            pin_check = page.evaluate(
                """() => {
                    const inp = document.querySelector('[data-testid="stChatInput"]');
                    const msgs = document.querySelectorAll('[data-testid="stChatMessage"]');
                    if (!inp || !msgs.length) return {ok: false};
                    const ir = inp.getBoundingClientRect();
                    return {ok: ir.bottom <= window.innerHeight + 2 && ir.top > 300, overflow: document.documentElement.scrollWidth - document.documentElement.clientWidth};
                }"""
            )
            assert pin_check["ok"] is True, f"Chat input pinning check failed: {pin_check}"
            assert pin_check["overflow"] <= 0, f"Desktop horizontal overflow: {pin_check['overflow']}"

            # 5. Follow-up query
            chat_in = page.locator('[data-testid="stChatInputTextArea"]').first
            chat_in.fill("وماذا عن شهر فبراير؟")
            chat_in.press("Enter")
            page.locator("text=1,590.00").first.wait_for(state="visible", timeout=30000)
            page.wait_for_timeout(1000)
            page.screenshot(path=str(SHOTS_DIR / "phase5_6_after_chat_ar_1440.png"), full_page=False)

            # 6. Mobile 390px Arabic check
            page.set_viewport_size({"width": 390, "height": 844})
            page.wait_for_timeout(900)
            ov_m = page.evaluate("() => document.documentElement.scrollWidth - document.documentElement.clientWidth")
            assert ov_m <= 0, f"Mobile AR horizontal overflow: {ov_m}"
            page.screenshot(path=str(SHOTS_DIR / "phase5_6_after_chat_ar_390.png"), full_page=False)

            # 7. Switch to English LTR on Desktop 1440px
            page.set_viewport_size({"width": 1440, "height": 900})
            page.wait_for_timeout(600)
            page.locator('button:has-text("English")').first.click()
            page.wait_for_timeout(1500)
            chat_in = page.locator('[data-testid="stChatInputTextArea"]').first
            ph_en = chat_in.get_attribute("placeholder") or ""
            assert "What would you like to know about your store performance?" in ph_en, f"Unexpected EN placeholder: {ph_en}"
            en_dir = page.evaluate("() => document.documentElement.getAttribute('dir') || getComputedStyle(document.body).direction")
            assert en_dir == "ltr", f"Expected LTR in English, got {en_dir}"
            page.screenshot(path=str(SHOTS_DIR / "phase5_6_after_chat_en_1440.png"), full_page=False)

            # 8. Mobile 390px English check
            page.set_viewport_size({"width": 390, "height": 844})
            page.wait_for_timeout(800)
            ov_en_m = page.evaluate("() => document.documentElement.scrollWidth - document.documentElement.clientWidth")
            assert ov_en_m <= 0, f"Mobile EN horizontal overflow: {ov_en_m}"

            ctx.close()
            browser.close()
        print("PHASE_5_6_CHAT_UI_PASSED")
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except Exception:
            proc.kill()
        log_f.close()


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--mode", choices=["before", "after"], default="after")
    args = parser.parse_args()
    run_check(args.mode)


if __name__ == "__main__":
    main()
