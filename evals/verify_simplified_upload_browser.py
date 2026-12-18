"""Browser verification of simplified local CSV upload (no secret required) + Public Demo restriction."""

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


def _wait_for_server(base_url: str, timeout_s: float = 35.0) -> None:
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(f"{base_url}/_stcore/health", timeout=2) as resp:
                if resp.status == 200:
                    return
        except Exception:
            time.sleep(0.5)
    raise RuntimeError(f"Server {base_url} did not become healthy.")


def _launch_browser(p):
    for kwargs in ({}, {"channel": "msedge"}, {"channel": "chrome"}):
        try:
            return p.chromium.launch(headless=True, **kwargs)
        except Exception:
            continue
    raise RuntimeError("No browser available.")


def _build_large_csv(path: Path) -> None:
    rows = ["order_id,date,product,category,quantity,unit_price,unit_cost,region"]
    for i in range(400):
        oid = f"ORD-{i:04d}"
        d = f"2026-01-{(i % 28) + 1:02d}"
        rows.append(f"{oid},{d},USB Hub,Electronics,2,50.00,30.00,North")
        rows.append(f"{oid},{d},Desk Mat,Accessories,3,20.00,10.00,South")
        if i % 10 == 0:
            rows.append(f"{oid},{d},Cable,Accessories,-2,10.00,6.00,East")
        else:
            rows.append(f"{oid},{d},Cable,Accessories,4,10.00,6.00,East")
    path.write_text("\n".join(rows) + "\n", encoding="utf-8")


def main() -> None:
    SHOTS_DIR.mkdir(parents=True, exist_ok=True)
    tmp_dir = Path(tempfile.mkdtemp(prefix="retailmind_upload_"))
    big_csv = tmp_dir / "large_store_1200.csv"
    _build_large_csv(big_csv)

    # 1. Trusted Local on 127.0.0.1 with NO RETAILMIND_LOCAL_DEV_SECRET
    port_local = 8593
    env_local = dict(os.environ)
    env_local.pop("RETAILMIND_LOCAL_DEV_SECRET", None)
    env_local.pop("ENVIRONMENT", None)
    env_local["RETAILMIND_DATA_DIR"] = str(tmp_dir / "local_data")
    env_local["RETAILMIND_SERVER_ADDRESS"] = "127.0.0.1"
    env_local["GEMINI_API_KEY"] = ""
    env_local["STREAMLIT_BROWSER_GATHER_USAGE_STATS"] = "false"

    log_l = open(tmp_dir / "local.log", "w", encoding="utf-8")
    p_local = subprocess.Popen(
        [sys.executable, "-m", "streamlit", "run", "app.py", "--server.port", str(port_local), "--server.headless", "true", "--server.address", "127.0.0.1"],
        cwd=str(WORKSPACE_ROOT),
        env=env_local,
        stdout=log_l,
        stderr=subprocess.STDOUT,
    )

    try:
        base_local = f"http://127.0.0.1:{port_local}"
        _wait_for_server(base_local)
        with sync_playwright() as p:
            browser = _launch_browser(p)
            ctx = browser.new_context(viewport={"width": 1440, "height": 900})
            page = ctx.new_page()
            page.goto(f"{base_local}/", wait_until="domcontentloaded", timeout=30000)
            upload_btn = page.locator("button:has-text('رفع ملف المتجر')").first
            upload_btn.wait_for(state="visible", timeout=25000)
            upload_btn.click()
            page.locator('input[type="file"]').first.wait_for(state="attached", timeout=25000)
            page.wait_for_timeout(800)

            # Assert NO password input exists in main Store Data area
            assert page.locator('[data-testid="stMain"] input[type="password"]').count() == 0, "Secret input should NOT exist in Store Data UI!"

            # Upload 1,200-row CSV directly without any secret and wait for active file card to render
            page.locator('input[type="file"]').first.set_input_files(str(big_csv))
            page.locator("text=1,200 صفًا").first.wait_for(state="visible", timeout=25000)
            page.wait_for_timeout(800)
            page.screenshot(path=str(SHOTS_DIR / "phase5_5_simplified_upload_local.png"), full_page=False)

            # Navigate to Overview Dashboard & verify large CSV metrics ($77,600.00 net revenue, 400 orders)
            page.locator('[data-testid="stSidebar"] label:has-text("الرئيسية")').first.click()
            page.locator("text=77,600.00").first.wait_for(state="visible", timeout=25000)

            # Verify Mobile 390px has no overflow
            page.set_viewport_size({"width": 390, "height": 844})
            page.wait_for_timeout(800)
            ov = page.evaluate("() => document.documentElement.scrollWidth - document.documentElement.clientWidth")
            assert ov <= 0, f"Unexpected mobile horizontal overflow: {ov}px"
            ctx.close()
            browser.close()
    finally:
        p_local.terminate()
        try:
            p_local.wait(timeout=5)
        except Exception:
            p_local.kill()
        log_l.close()

    # 2. Public Demo mode (ENVIRONMENT=production) MUST still reject custom CSV upload
    port_pub = 8592
    env_pub = dict(os.environ)
    env_pub["ENVIRONMENT"] = "production"
    env_pub["RETAILMIND_DATA_DIR"] = str(tmp_dir / "pub_data")
    env_pub["GEMINI_API_KEY"] = ""
    env_pub["STREAMLIT_BROWSER_GATHER_USAGE_STATS"] = "false"

    log_p = open(tmp_dir / "pub.log", "w", encoding="utf-8")
    p_pub = subprocess.Popen(
        [sys.executable, "-m", "streamlit", "run", "app.py", "--server.port", str(port_pub), "--server.headless", "true", "--server.address", "127.0.0.1"],
        cwd=str(WORKSPACE_ROOT),
        env=env_pub,
        stdout=log_p,
        stderr=subprocess.STDOUT,
    )
    try:
        base_pub = f"http://127.0.0.1:{port_pub}"
        _wait_for_server(base_pub)
        with sync_playwright() as p:
            browser = _launch_browser(p)
            ctx = browser.new_context(viewport={"width": 1440, "height": 900})
            page = ctx.new_page()
            page.goto(f"{base_pub}/", wait_until="domcontentloaded", timeout=30000)
            page.locator('[data-testid="stSidebar"] label:has-text("بيانات المتجر")').first.wait_for(state="visible", timeout=25000)
            page.locator('[data-testid="stSidebar"] label:has-text("بيانات المتجر")').first.click()
            page.locator('input[type="file"]').first.wait_for(state="attached", timeout=25000)
            page.wait_for_timeout(600)
            page.locator('input[type="file"]').first.set_input_files(str(big_csv))
            alert = page.locator('[data-testid="stMain"] [data-testid="stAlert"]').first
            alert.wait_for(state="visible", timeout=25000)
            assert "127.0.0.1" in alert.inner_text() or "وضع العرض" in alert.inner_text()
            ctx.close()
            browser.close()
    finally:
        p_pub.terminate()
        try:
            p_pub.wait(timeout=5)
        except Exception:
            p_pub.kill()
        log_p.close()

    print("SIMPLIFIED_UPLOAD_BROWSER_PASSED")


if __name__ == "__main__":
    main()
