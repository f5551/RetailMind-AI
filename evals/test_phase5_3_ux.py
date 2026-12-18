"""Phase 5.3 — Permanent UX, Theme Contrast & KaTeX Escaping Regression Tests."""

from __future__ import annotations

from pathlib import Path

from src.retailmind.ui.i18n import TRANSLATIONS, get_layout_css, t

WORKSPACE_ROOT = Path(__file__).resolve().parent.parent


def test_dark_and_auto_theme_css_contrast_selectors() -> None:
    """Ensure dark and auto themes style selectboxes, popovers, and header pills with high-contrast rules."""
    dark_css = get_layout_css("ar", theme="dark")
    auto_css = get_layout_css("en", theme="auto")

    for selector in (
        ".header-date-pill",
        ".rm-header-badge",
        '[data-baseweb="select"] > div',
        '[data-baseweb="popover"] [role="option"]',
    ):
        assert selector in dark_css, f"Missing dark-mode contrast selector: {selector}"
        assert selector in auto_css, f"Missing auto-mode contrast selector: {selector}"

    assert "@media (prefers-color-scheme: dark)" in auto_css


def test_memory_katex_dollar_escaping_and_dev_badge_contrast_in_app() -> None:
    """Verify Memory Explorer escapes '$' before markdown rendering, strips internals, and dev badge has dark background."""
    import re
    from app import format_history_summary_for_user

    sample_raw = (
        "[Session=sess_abc, Dataset=1234567890ab] "
        "Sales Summary [Tool=summarize_sales, Period=all_dates, Currency=USD]: "
        "Orders=15, Revenue=$2,945.00, GrossProfit=$1,525.50, Margin=51.8%"
    )
    rendered_ar = format_history_summary_for_user(sample_raw, "ar")
    rendered_en = format_history_summary_for_user(sample_raw, "en")

    for rendered in (rendered_ar, rendered_en):
        # Every '$' must be escaped as '\$' to prevent KaTeX math rendering
        assert r"\$2,945.00" in rendered
        assert r"\$1,525.50" in rendered
        assert re.search(r"(?<!\\)\$", rendered) is None, f"Unescaped '$' found in: {rendered}"
        # Internal IDs, fingerprints, and tool names must not leak to merchant view
        assert "Session=" not in rendered
        assert "Dataset=" not in rendered
        assert "Tool=" not in rendered

    app_src = (WORKSPACE_ROOT / "app.py").read_text(encoding="utf-8")
    assert "rgba(16, 185, 129, 0.20)" in app_src, "Developer sidebar badge must use high-contrast dark background"


def test_all_8_views_and_bilingual_keys_present() -> None:
    """Verify all 8 views and core UX keys exist in both Arabic and English."""
    app_src = (WORKSPACE_ROOT / "app.py").read_text(encoding="utf-8")
    assert 'MERCHANT_VIEWS = ["overview", "agent", "dataset", "reports", "memory", "settings", "help"]' in app_src
    assert 'DEVELOPER_VIEWS = ["audit"]' in app_src

    required_keys = [
        "settings_theme_light",
        "settings_theme_dark",
        "settings_theme_auto",
        "reports_btn_approve",
        "reports_btn_reject",
        "history_btn_details",
    ]
    for key in required_keys:
        assert key in TRANSLATIONS
        assert t(key, "ar") != key
        assert t(key, "en") != key
