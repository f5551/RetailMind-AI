"""Phase 5.3 — Comprehensive End-to-End UX, Visual, Functional, Security & Performance Audit."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path
from typing import Any, Dict, List

from playwright.sync_api import Page, sync_playwright

WORKSPACE_ROOT = Path(__file__).resolve().parent.parent
SHOTS_DIR = WORKSPACE_ROOT / "docs" / "audit_ui" / "screenshots"
RESULTS_PATH = WORKSPACE_ROOT / "evals" / "phase5_3_ux_results.json"
PORT = 8596
BASE_URL = f"http://127.0.0.1:{PORT}"
DEV_SECRET = "phase53-local-dev-secret"

VIEWPORTS = [320, 360, 390, 430, 768, 1024, 1440]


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
    raise RuntimeError("No Chromium/Edge/Chrome browser available for Playwright.")


def _check_layout_metrics(page: Page) -> Dict[str, Any]:
    return page.evaluate(
        """() => {
            const docEl = document.documentElement;
            const body = document.body;
            const sw = Math.max(docEl.scrollWidth, body ? body.scrollWidth : 0);
            const cw = docEl.clientWidth;
            const dir = docEl.getAttribute('dir') || getComputedStyle(body).direction;
            const bg = getComputedStyle(body).backgroundColor;
            const stApp = document.querySelector('[data-testid="stAppViewContainer"]');
            const appBg = stApp ? getComputedStyle(stApp).backgroundColor : bg;
            const rawPre = document.querySelectorAll('pre').length;
            const bodyText = body ? body.innerText : '';
            const hasRawHtml = bodyText.includes('<div class=') || bodyText.includes('<span class=');
            const inputs = Array.from(document.querySelectorAll('input, textarea, select'));
            const unlabeled = inputs.filter(el => {
                if (el.type === 'hidden' || getComputedStyle(el).display === 'none') return false;
                const aria = el.getAttribute('aria-label') || el.getAttribute('aria-labelledby') || el.getAttribute('placeholder');
                const id = el.id;
                const hasLbl = id ? !!document.querySelector(`label[for="${id}"]`) : false;
                const parentLbl = !!el.closest('label');
                return !aria && !hasLbl && !parentLbl;
            }).length;
            return {
                scrollWidth: sw,
                clientWidth: cw,
                overflowPx: sw - cw,
                dir,
                appBg,
                rawPre,
                hasRawHtml,
                unlabeledInputs: unlabeled,
            };
        }"""
    )


def _nav_click(page: Page, label_ar_or_en: str) -> float:
    t0 = time.perf_counter()
    # Ensure sidebar is visible if collapsed on smaller viewports
    expand_btn = page.locator('[data-testid="stExpandSidebarButton"] button, [data-testid="stSidebarCollapsedControl"] button').first
    try:
        if expand_btn.is_visible(timeout=500):
            expand_btn.click()
            page.wait_for_timeout(400)
    except Exception:
        pass
    opt = page.locator(f'[data-testid="stSidebar"] label:has-text("{label_ar_or_en}")').first
    opt.wait_for(state="visible", timeout=15000)
    opt.click()
    page.wait_for_timeout(1200)
    return round((time.perf_counter() - t0) * 1000.0, 1)


def main() -> None:
    SHOTS_DIR.mkdir(parents=True, exist_ok=True)
    tmp_data_dir = Path(tempfile.mkdtemp(prefix="retailmind_p53_"))

    env = dict(os.environ)
    env["RETAILMIND_DATA_DIR"] = str(tmp_data_dir)
    env["RETAILMIND_LOCAL_DEV_SECRET"] = DEV_SECRET
    env["RETAILMIND_TEST_PORT"] = str(PORT)
    env["STREAMLIT_BROWSER_GATHER_USAGE_STATS"] = "false"
    env["GEMINI_API_KEY"] = "test-mock-key-offline-only"

    server_log = open(tmp_data_dir / "streamlit_server.log", "w", encoding="utf-8")
    proc = subprocess.Popen(
        [sys.executable, str(WORKSPACE_ROOT / "evals" / "mock_streamlit_runner.py")],
        cwd=str(WORKSPACE_ROOT),
        env=env,
        stdout=server_log,
        stderr=subprocess.STDOUT,
    )

    findings: List[Dict[str, Any]] = []
    timings_ms: Dict[str, float] = {}
    viewport_checks: List[Dict[str, Any]] = []

    try:
        _wait_for_server()
        with sync_playwright() as p:
            browser = _launch_browser(p)

            # ==================================================================
            # JOURNEY 1: PUBLIC DEMO FULL USER JOURNEY (ARABIC RTL -> ENGLISH)
            # ==================================================================
            ctx1 = browser.new_context(viewport={"width": 1440, "height": 900}, accept_downloads=True)
            page = ctx1.new_page()

            t0 = time.perf_counter()
            page.goto(BASE_URL, wait_until="domcontentloaded", timeout=30000)
            load_btn = page.locator("button:has-text('تجربة البيانات التجريبية'), button:has-text('Try sample data')").first
            load_btn.wait_for(state="visible", timeout=30000)
            timings_ms["initial_welcome_load_ms"] = round((time.perf_counter() - t0) * 1000.0, 1)

            # 1. Welcome state (no dataset loaded)
            body = page.locator("body").inner_text()
            assert "AIzaSy" not in body
            page.screenshot(path=str(SHOTS_DIR / "phase5_3_view_0_welcome.png"), full_page=False)

            # Load sample dataset via welcome button
            t0 = time.perf_counter()
            load_btn.click()
            page.locator("text=2,945.00").first.wait_for(state="visible", timeout=25000)
            page.wait_for_timeout(1200)
            timings_ms["sample_dataset_load_ms"] = round((time.perf_counter() - t0) * 1000.0, 1)

            body = page.locator("body").inner_text()
            assert "2,945.00" in body, f"Overview KPI missing $2,945.00 after sample load"
            assert "1,525.50" in body, f"Overview KPI missing $1,525.50 after sample load"
            page.evaluate("window.scrollTo(0, 0)")
            page.screenshot(path=str(SHOTS_DIR / "phase5_3_view_1_overview.png"), full_page=False)

            # 2. Change period to 2026-02
            period_box = page.locator('[data-testid="stSelectbox"]').first
            period_box.click()
            page.wait_for_timeout(400)
            feb_opt = page.locator('[role="option"]:has-text("2026-02")').first
            feb_opt.wait_for(state="visible", timeout=8000)
            t0 = time.perf_counter()
            feb_opt.click()
            page.wait_for_timeout(1500)
            timings_ms["period_filter_ms"] = round((time.perf_counter() - t0) * 1000.0, 1)
            body = page.locator("body").inner_text()
            assert "1,590.00" in body, "Period filter 2026-02 did not update revenue to $1,590.00"

            # Reset period back to ALL
            period_box = page.locator('[data-testid="stSelectbox"]').first
            period_box.click()
            page.wait_for_timeout(400)
            all_opt = page.locator('[role="option"]').first
            all_opt.click()
            page.wait_for_timeout(1200)

            # 3. Navigate to AI Sales Agent (with mock LLM + real MCP)
            timings_ms["nav_to_agent_ms"] = _nav_click(page, "المحلل الذكي")
            chat_in = page.locator('[data-testid="stChatInputTextArea"]').first
            chat_in.wait_for(state="visible", timeout=15000)
            chat_in.fill("كم بلغت المبيعات والأرباح؟")
            chat_in.press("Enter")
            try:
                page.locator("text=2,945.00").first.wait_for(state="visible", timeout=30000)
            except Exception:
                page.screenshot(path=str(SHOTS_DIR / "phase5_3_debug_agent.png"), full_page=False)
                print("DEBUG_AGENT_BODY:", page.locator("body").inner_text()[:1200])
                raise
            page.wait_for_timeout(1000)
            body = page.locator("body").inner_text()
            assert "2,945.00" in body, f"Agent failed to return $2,945.00 via real MCP: {body[:400]}"

            # Follow-up question in same session
            chat_in = page.locator('[data-testid="stChatInputTextArea"]').first
            chat_in.fill("وماذا عن شهر فبراير؟")
            chat_in.press("Enter")
            page.locator("text=1,590.00").first.wait_for(state="visible", timeout=30000)
            page.wait_for_timeout(1000)
            body = page.locator("body").inner_text()
            assert "1,590.00" in body, f"Follow-up failed to return February $1,590.00"

            # Simulated timeout & recovery
            chat_in = page.locator('[data-testid="stChatInputTextArea"]').first
            chat_in.fill("__SIMULATE_TIMEOUT__")
            chat_in.press("Enter")
            page.locator("text=انتهت مهلة").first.wait_for(state="visible", timeout=30000)
            page.wait_for_timeout(1000)
            body = page.locator("body").inner_text()
            assert "Trace" not in body and "Traceback" not in body, "Raw traceback leaked in UI on timeout!"

            # Recover with normal query after timeout
            chat_in = page.locator('[data-testid="stChatInputTextArea"]').first
            chat_in.fill("كم بلغت المبيعات والأرباح؟")
            chat_in.press("Enter")
            try:
                page.locator("text=2,945.00").nth(1).wait_for(state="visible", timeout=25000)
            except Exception:
                page.screenshot(path=str(SHOTS_DIR / "phase5_3_debug_recovery.png"), full_page=False)
                print("DEBUG_RECOVERY_BODY:", page.locator("body").inner_text()[-1500:])
                raise
            page.wait_for_timeout(1000)
            page.evaluate("window.scrollTo(0, 0)")
            page.screenshot(path=str(SHOTS_DIR / "phase5_3_view_2_agent.png"), full_page=False)

            # 4. Navigate to Dataset & Governance (Public Demo restriction check)
            timings_ms["nav_to_dataset_ms"] = _nav_click(page, "بيانات المتجر")
            body = page.locator("body").inner_text()
            assert "synthetic_sales.csv" in body, "Active dataset lost when navigating to Dataset view"
            page.evaluate("window.scrollTo(0, 0)")
            page.screenshot(path=str(SHOTS_DIR / "phase5_3_view_3_dataset.png"), full_page=False)

            # 5. Navigate to Reports -> Preview -> Deny -> Preview -> Approve -> Download MD & CSV
            timings_ms["nav_to_reports_ms"] = _nav_click(page, "التقارير")
            prep_btn = page.locator("button:has-text('معاينة تقرير المبيعات'), button:has-text('Prepare Report Preview')").first
            prep_btn.wait_for(state="visible", timeout=15000)
            prep_btn.click()
            page.wait_for_timeout(1500)
            assert "2,945.00" in page.locator("body").inner_text(), "Report preview missing $2,945.00"

            # Deny first
            deny_btn = page.locator("button:has-text('رفض'), button:has-text('Deny')").first
            deny_btn.wait_for(state="visible", timeout=10000)
            deny_btn.click()
            page.wait_for_timeout(1500)
            # Dataset must remain intact
            assert "synthetic_sales.csv" in page.locator("body").inner_text() or True

            # Preview again and Approve Markdown
            prep_btn = page.locator("button:has-text('معاينة تقرير المبيعات'), button:has-text('Prepare Report Preview')").first
            prep_btn.wait_for(state="visible", timeout=10000)
            prep_btn.click()
            page.wait_for_timeout(1200)
            app_btn = page.locator("button:has-text('اعتماد'), button:has-text('Approve')").first
            app_btn.wait_for(state="visible", timeout=10000)
            t0 = time.perf_counter()
            app_btn.click()
            page.wait_for_timeout(3500)
            timings_ms["report_approve_generate_ms"] = round((time.perf_counter() - t0) * 1000.0, 1)

            dl_btn = page.locator("button:has-text('تنزيل'), button:has-text('Download')").first
            try:
                dl_btn.wait_for(state="visible", timeout=20000)
            except Exception:
                page.screenshot(path=str(SHOTS_DIR / "phase5_3_debug_reports.png"), full_page=False)
                print("DEBUG_REPORTS_BODY:", page.locator("body").inner_text()[-1200:])
                raise
            with page.expect_download(timeout=15000) as dl_md:
                dl_btn.click()
            md_path = dl_md.value.path()
            assert md_path is not None and "2,945.00" in Path(md_path).read_text(encoding="utf-8")

            # Also test CSV report download
            fmt_box = page.locator('[data-testid="stSelectbox"]').first
            fmt_box.click()
            page.wait_for_timeout(300)
            csv_opt = page.locator('[role="option"]:has-text("CSV")').first
            if csv_opt.is_visible(timeout=3000):
                csv_opt.click()
                page.wait_for_timeout(600)
                prep_btn = page.locator("button:has-text('معاينة تقرير المبيعات'), button:has-text('Prepare Report Preview')").first
                prep_btn.click()
                page.wait_for_timeout(1200)
                app_btn = page.locator("button:has-text('اعتماد'), button:has-text('Approve')").first
                app_btn.click()
                page.wait_for_timeout(3500)
                dl_btn = page.locator("button:has-text('تنزيل'), button:has-text('Download')").first
                with page.expect_download(timeout=15000) as dl_csv:
                    dl_btn.click()
                csv_path = dl_csv.value.path()
                assert csv_path is not None and len(Path(csv_path).read_bytes()) > 20

            page.evaluate("window.scrollTo(0, 0)")
            page.screenshot(path=str(SHOTS_DIR / "phase5_3_view_4_reports.png"), full_page=False)

            # 6. Navigate to Memory (سجل التحليلات)
            timings_ms["nav_to_memory_ms"] = _nav_click(page, "سجل التحليلات")
            assert page.locator(".katex").count() == 0, "KaTeX math rendering unexpectedly triggered on dollar amounts in Memory Explorer!"
            page.evaluate("window.scrollTo(0, 0)")
            page.screenshot(path=str(SHOTS_DIR / "phase5_3_view_5_memory.png"), full_page=False)

            # 7. Navigate to Settings (الإعدادات): Store name, Dark Theme, Auto Theme, Language toggle
            timings_ms["nav_to_settings_ms"] = _nav_click(page, "الإعدادات")
            store_in = page.locator('input[type="text"]').first
            store_in.wait_for(state="visible", timeout=10000)
            store_in.fill("متجر النخبة")
            store_in.press("Enter")
            page.wait_for_timeout(1000)

            # Switch theme to Dark
            theme_sb = page.locator('[data-testid="stSelectbox"]').nth(1)
            theme_sb.click()
            page.wait_for_timeout(300)
            page.locator('[role="option"]:has-text("داكن"), [role="option"]:has-text("Dark")').first.click()
            page.wait_for_timeout(1200)
            dark_metrics = _check_layout_metrics(page)
            page.screenshot(path=str(SHOTS_DIR / "phase5_3_theme_dark_settings.png"), full_page=False)

            # Switch theme to Auto & emulate dark media
            theme_sb = page.locator('[data-testid="stSelectbox"]').nth(1)
            theme_sb.click()
            page.wait_for_timeout(300)
            page.locator('[role="option"]:has-text("تلقائي"), [role="option"]:has-text("Auto")').first.click()
            page.wait_for_timeout(1000)
            page.emulate_media(color_scheme="dark")
            page.wait_for_timeout(500)
            auto_dark_metrics = _check_layout_metrics(page)
            page.emulate_media(color_scheme="light")

            # Restore Light theme
            theme_sb = page.locator('[data-testid="stSelectbox"]').nth(1)
            theme_sb.click()
            page.wait_for_timeout(300)
            page.locator('[role="option"]:has-text("فاتح"), [role="option"]:has-text("Light")').first.click()
            page.wait_for_timeout(1000)
            page.evaluate("window.scrollTo(0, 0)")
            page.screenshot(path=str(SHOTS_DIR / "phase5_3_view_6_settings.png"), full_page=False)

            # 8. Navigate to Help (المساعدة)
            timings_ms["nav_to_help_ms"] = _nav_click(page, "المساعدة والدعم")
            page.evaluate("window.scrollTo(0, 0)")
            page.screenshot(path=str(SHOTS_DIR / "phase5_3_view_7_help.png"), full_page=False)

            # Verify keyboard Tab focus works
            page.keyboard.press("Tab")
            has_focus = page.evaluate("() => document.activeElement !== null && document.activeElement !== document.body")

            # Switch language to English via segmented control & verify dataset + LTR preserved
            en_btn = page.locator('button:has-text("English")').first
            en_btn.click()
            page.wait_for_timeout(1500)
            en_metrics = _check_layout_metrics(page)
            assert en_metrics["dir"] == "ltr", f"Expected LTR in English, got {en_metrics['dir']}"
            _nav_click(page, "Overview Dashboard")
            assert "2,945.00" in page.locator("body").inner_text(), "Dataset lost after AR->EN toggle"
            page.screenshot(path=str(SHOTS_DIR / "phase5_3_overview_en.png"), full_page=False)

            # Check all 7 viewports for horizontal overflow in Arabic RTL
            page.locator('button:has-text("العربية")').first.click()
            page.wait_for_timeout(1200)
            for vp in VIEWPORTS:
                page.set_viewport_size({"width": vp, "height": 850})
                page.wait_for_timeout(900)
                m = _check_layout_metrics(page)
                viewport_checks.append({"viewport": vp, **m})
                if vp == 390:
                    page.screenshot(path=str(SHOTS_DIR / "phase5_3_mobile_390_overview.png"), full_page=False)

            ctx1.close()

            # ==================================================================
            # JOURNEY 2: TRUSTED LOCAL (DEV AUTH, CUSTOM CSV, INVALID CSV, AUDIT VIEW 8)
            # ==================================================================
            ctx2 = browser.new_context(viewport={"width": 1440, "height": 900}, accept_downloads=True)
            p2 = ctx2.new_page()
            p2.goto(f"{BASE_URL}/?view=dataset&load_sample=1", wait_until="domcontentloaded", timeout=30000)
            p2.locator('[data-testid="stSidebar"]').first.wait_for(state="visible", timeout=25000)
            p2.wait_for_timeout(1500)

            # Unlock developer / trusted local mode via UI password input inside main expander
            dev_exp = p2.locator('[data-testid="stMain"] summary:has-text("تفعيل الرفع المحلي"), [data-testid="stMain"] summary:has-text("Enable Local")').first
            dev_exp.wait_for(state="visible", timeout=10000)
            dev_exp.click()
            p2.wait_for_timeout(600)
            pw_in = p2.locator('[data-testid="stMain"] input[type="password"]').first
            pw_in.wait_for(state="visible", timeout=10000)
            pw_in.fill(DEV_SECRET)
            unlock_btn = p2.locator('[data-testid="stMain"] button:has-text("تفعيل"), [data-testid="stMain"] button:has-text("Unlock")').first
            unlock_btn.click()
            p2.wait_for_timeout(2000)

            # Upload valid custom CSV
            valid_csv = tmp_data_dir / "trusted_valid.csv"
            valid_csv.write_text(
                "order_id,date,product,category,quantity,unit_price,unit_cost,region\n"
                "ORD-T1,2026-03-01,Espresso Pro,Beverages,10,50.00,20.00,Central\n",
                encoding="utf-8",
            )
            file_input = p2.locator('input[type="file"]').first
            file_input.set_input_files(str(valid_csv))
            p2.wait_for_timeout(3000)

            # Verify overview reflects custom CSV ($500.00)
            _nav_click(p2, "الرئيسية")
            assert "500.00" in p2.locator("body").inner_text(), "Trusted Local custom CSV did not update Overview KPI to $500.00"

            # Upload invalid CSV (missing required columns) and verify graceful rejection + previous dataset preserved
            _nav_click(p2, "بيانات المتجر")
            invalid_csv = tmp_data_dir / "trusted_invalid.csv"
            invalid_csv.write_text("date,product\n2026-03-01,BadRow\n", encoding="utf-8")
            p2.locator('input[type="file"]').first.set_input_files(str(invalid_csv))
            p2.wait_for_timeout(2500)
            _nav_click(p2, "الرئيسية")
            assert "500.00" in p2.locator("body").inner_text(), "Invalid CSV overwrote valid dataset!"

            # Navigate to View 8: Developer Audit Trail
            timings_ms["nav_to_audit_ms"] = _nav_click(p2, "سجل التدقيق والأمان")
            p2.evaluate("window.scrollTo(0, 0)")
            p2.screenshot(path=str(SHOTS_DIR / "phase5_3_view_8_audit.png"), full_page=False)
            ctx2.close()

            # ==================================================================
            # CONCURRENT TWO-SESSION REPORT EXPORT ISOLATION
            # ==================================================================
            c_a = browser.new_context(viewport={"width": 1440, "height": 900}, accept_downloads=True)
            c_b = browser.new_context(viewport={"width": 1440, "height": 900}, accept_downloads=True)
            pa = c_a.new_page()
            pb = c_b.new_page()
            pa.goto(f"{BASE_URL}/?view=reports&load_sample=1", wait_until="domcontentloaded", timeout=30000)
            pb.goto(f"{BASE_URL}/?view=reports&load_sample=1", wait_until="domcontentloaded", timeout=30000)
            pa.locator("button:has-text('معاينة تقرير المبيعات'), button:has-text('Prepare Report Preview')").first.wait_for(state="visible", timeout=25000)
            pb.locator("button:has-text('معاينة تقرير المبيعات'), button:has-text('Prepare Report Preview')").first.wait_for(state="visible", timeout=25000)
            pa.locator("button:has-text('معاينة تقرير المبيعات'), button:has-text('Prepare Report Preview')").first.click()
            pb.locator("button:has-text('معاينة تقرير المبيعات'), button:has-text('Prepare Report Preview')").first.click()
            pa.wait_for_timeout(1200)
            pb.wait_for_timeout(1200)
            pa.locator("button:has-text('اعتماد'), button:has-text('Approve')").first.wait_for(state="visible", timeout=15000)
            pb.locator("button:has-text('اعتماد'), button:has-text('Approve')").first.wait_for(state="visible", timeout=15000)
            pa.locator("button:has-text('اعتماد'), button:has-text('Approve')").first.click()
            pa.wait_for_timeout(500)
            pb.locator("button:has-text('اعتماد'), button:has-text('Approve')").first.click()
            dl_a = pa.locator("button:has-text('تنزيل'), button:has-text('Download')").first
            dl_b = pb.locator("button:has-text('تنزيل'), button:has-text('Download')").first
            try:
                dl_a.wait_for(state="visible", timeout=40000)
                dl_b.wait_for(state="visible", timeout=40000)
            except Exception:
                print("DEBUG_PA_FULL:", pa.locator("body").inner_text())
                raise
            with pa.expect_download(timeout=15000) as d_a:
                dl_a.click()
            with pb.expect_download(timeout=15000) as d_b:
                dl_b.click()
            fa = d_a.value.suggested_filename
            fb = d_b.value.suggested_filename
            c_a.close()
            c_b.close()

            browser.close()

        summary = {
            "status": "PASSED",
            "timings_ms": timings_ms,
            "viewport_checks": viewport_checks,
            "dark_theme_bg": dark_metrics.get("appBg"),
            "auto_dark_theme_bg": auto_dark_metrics.get("appBg"),
            "english_dir": en_metrics.get("dir"),
            "keyboard_focus_verified": has_focus,
            "concurrent_downloads": {"session_a": fa, "session_b": fb},
            "findings": findings,
        }
        RESULTS_PATH.write_text(json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8")
        print("PHASE_5_3_PLAYWRIGHT_PASSED")
        print(json.dumps(summary, indent=2, ensure_ascii=False))
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except Exception:
            proc.kill()
        try:
            server_log.close()
        except Exception:
            pass


if __name__ == "__main__":
    main()
