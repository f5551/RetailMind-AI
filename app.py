"""RetailMind AI — Production Streamlit Web Application (Bilingual Arabic/English).

A professional, single-agent retail analytics dashboard powered by:
- Google Gemini API (gemini-3.1-flash-lite)
- Model Context Protocol (MCP) Python SDK v2 over stdio transport
- Persistent SQLite Memory & Audit Logging
- Human-in-the-Loop write approvals (ask_on_write)
- Exact token metering and budget guardrails ($0.10 cap)
- Full Arabic (RTL) & English (LTR) language switching with complete translations
"""

import asyncio
import base64
import hashlib
import hmac
import html
import io
import os
import re
import sys
import textwrap
import uuid
from datetime import date
from functools import lru_cache
from pathlib import Path
from typing import Any, Dict, Optional

# Windows SSL certificate resolution
try:
    import truststore
    truststore.inject_into_ssl()
except Exception:
    pass

import pandas as pd
import streamlit as st

# Configure Root Workspace
WORKSPACE_ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(WORKSPACE_ROOT))

from src.retailmind.agent.auth_service import AuthorizationService, compute_parameters_hash
from src.retailmind.agent.loop import AgentResult, RetailMindAgent
from src.retailmind.tools.implementations import build_executive_report_sections
from src.retailmind.audit.logger import AuditLogger
from src.retailmind.config import settings
from src.retailmind.data.loader import (
    DatasetManager,
    ProcessedDataset,
    RowLimitExceededError,
    format_currency_amount,
    is_local_interface_bound,
    is_production_mode,
    is_trusted_local_runtime,
)
from src.retailmind.mcp.client import RetailMindMCPClient
from src.retailmind.memory.manager import SQLiteMemoryManager
from src.retailmind.tools.implementations import count_distinct_orders
from src.retailmind.ui.i18n import get_layout_css, t
from src.retailmind.ui.icons import get_svg_icon

# -----------------------------------------------------------------------------
# Streamlit Page Configuration & Modern SaaS Styling
# -----------------------------------------------------------------------------
st.set_page_config(
    page_title="RetailMind AI — Autonomous Retail Analytics",
    page_icon="🛍️",
    layout="wide",
    initial_sidebar_state="expanded",
)

# -----------------------------------------------------------------------------
# Session State Initialization
# -----------------------------------------------------------------------------
if "lang" in st.query_params and st.query_params["lang"] in ["ar", "en"]:
    st.session_state.language = st.query_params["lang"]
elif "language" not in st.session_state:
    st.session_state.language = "ar"

MERCHANT_VIEWS = ["overview", "agent", "dataset", "reports", "memory", "settings", "help"]
DEVELOPER_VIEWS = ["audit"]
ALL_VIEWS = MERCHANT_VIEWS + DEVELOPER_VIEWS

if "current_view_key" not in st.session_state:
    if "view" in st.query_params and st.query_params["view"] in ALL_VIEWS:
        st.session_state.current_view_key = st.query_params["view"]
    else:
        st.session_state.current_view_key = "overview"

if "session_id" not in st.session_state:
    st.session_state.session_id = f"sess_{uuid.uuid4().hex[:8]}"

if "user_id" not in st.session_state:
    st.session_state.user_id = f"user_{uuid.uuid4().hex[:12]}"

if "chat_history" not in st.session_state:
    st.session_state.chat_history = []

if "pending_approval" not in st.session_state:
    st.session_state.pending_approval = None

if "local_dev_token" not in st.session_state:
    st.session_state.local_dev_token = None

# Level 2 Security: Strip unauthorized or sensitive query parameters immediately (strict whitelist)
ALLOWED_QUERY_PARAMS = {"lang", "view", "load_sample", "revoke_dev"}
for param_key in list(st.query_params.keys()):
    if param_key not in ALLOWED_QUERY_PARAMS:
        try:
            del st.query_params[param_key]
        except Exception:
            pass

if is_local_interface_bound():
    if st.query_params.get("revoke_dev") == "1":
        st.session_state.local_dev_token = None
        try:
            del st.query_params["revoke_dev"]
        except Exception:
            pass


def terminate_session_state(state: Any) -> str:
    """Safely ends the active session, cleans temporary session snapshot, revokes privileges/approvals, and rotates session_id without deleting saved reports or SQLite memory."""
    old_session_id = state.get("session_id")
    if old_session_id:
        try:
            DatasetManager.clear_session(old_session_id)
        except Exception:
            DatasetManager._sessions.pop(old_session_id, None)
    new_session_id = f"sess_{uuid.uuid4().hex[:8]}"
    state["session_id"] = new_session_id
    state["local_dev_token"] = None
    state["pending_approval"] = None
    state["pending_column_mapping_upload"] = None
    state["last_generated_report"] = None
    state["staged_prompt"] = None
    state["session_reports"] = []
    state["chat_history"] = []
    state["dataset_loaded"] = False
    state["active_csv_path"] = None
    state["active_filename"] = None
    state["dataset_fingerprint"] = None
    state["store_name"] = ""
    state["confirm_logout_pending"] = False
    state["current_view_key"] = "overview"
    lang_cur = state.get("language", "ar")
    try:
        state[f"nav_radio_widget_{lang_cur}"] = "overview"
    except Exception:
        pass
    return new_session_id


def check_developer_authorization() -> bool:
    """Secure server-side check for developer authorization.
    
    Level 2 Isolation Rules:
    1. Loopback binding only (fails closed on public interfaces).
    2. Compares session-bound local_dev_token against RETAILMIND_LOCAL_DEV_SECRET using hmac.compare_digest.
    3. Global server environment tokens do not grant ambient developer privileges to UI sessions.
    4. URL tokens are strictly rejected and stripped to prevent credential leaks.
    """
    if not is_local_interface_bound():
        return False
    configured_secret = os.getenv("RETAILMIND_LOCAL_DEV_SECRET")
    if not configured_secret:
        return False
    current_token = st.session_state.get("local_dev_token")
    if not current_token or not isinstance(current_token, str):
        return False
    return hmac.compare_digest(current_token, configured_secret)


def is_trusted_local_session() -> bool:
    """Automatic server-side Trusted Local check (loopback + non-production + non-proxied; never from URL/user input)."""
    req_headers = getattr(getattr(st, "context", None), "headers", None)
    return is_trusted_local_runtime(headers=req_headers)

if "dataset_loaded" not in st.session_state:
    st.session_state.dataset_loaded = False
    st.session_state.active_csv_path = None
    st.session_state.active_filename = "None"
    st.session_state.dataset_fingerprint = ""

if "last_generated_report" not in st.session_state:
    st.session_state.last_generated_report = None

if "session_reports" not in st.session_state:
    st.session_state.session_reports = []

if "ui_theme" not in st.session_state:
    st.session_state.ui_theme = "light"

if "store_name" not in st.session_state:
    st.session_state.store_name = ""

lang = st.session_state.language


def render_trusted_html(html_str: str) -> None:
    """Render trusted, application-authored HTML safely without CommonMark indentation bugs."""
    # Strip any leading whitespace from every line so CommonMark never treats 4+ spaces as indented code blocks!
    clean_html = re.sub(r"^[ \t]+", "", textwrap.dedent(html_str).strip(), flags=re.MULTILINE)
    st.markdown(clean_html, unsafe_allow_html=True)


def _navigate_to_view(target_view: str) -> None:
    """Shared session-safe view navigation callback."""
    st.session_state.current_view_key = target_view
    st.session_state[f"nav_radio_widget_{st.session_state.language}"] = target_view


def _render_standard_view_header(title: str, subtitle: str) -> None:
    """Shared top header with data-source badge and language toggle."""
    badge_text = t("ds_badge_none", lang)
    bg, border, color, dot = "#FFFFFF", "#DCE6E1", "#52665F", "#94a3b8"
    if st.session_state.get("dataset_loaded", False):
        try:
            _cur_ds = DatasetManager.get_dataset(st.session_state.session_id)
            if _cur_ds.is_synthetic:
                badge_text = t("ds_badge_demo", lang)
                bg, border, color, dot = "#FEF3C7", "#FDE68A", "#92400E", "#D97706"
            else:
                badge_text = t("ds_badge_store", lang)
                bg, border, color, dot = "#EAF6F1", "#C8D9CF", "#064E3B", "#047857"
        except Exception:
            pass

    h_c1, h_c2 = st.columns([5.2, 3.8])
    with h_c1:
        render_trusted_html(
            f"""
            <div style="padding: 2px 0 6px 0; direction: {'rtl' if lang == 'ar' else 'ltr'}; text-align: {'right' if lang == 'ar' else 'left'};">
                <h1 style="margin: 0; font-size: 1.72rem; font-weight: 800; color: #142C25; letter-spacing: -0.02em; line-height: 1.2;">
                    {title}
                </h1>
                <div style="color: #52665F; font-size: 0.88rem; margin-top: 4px; font-weight: 500;">
                    {subtitle}
                </div>
            </div>
            """
        )
    with h_c2:
        s_c1, s_c2 = st.columns([1.8, 2.0])
        with s_c1:
            render_trusted_html(
                f"""
                <div style="display: flex; align-items: center; justify-content: flex-end; gap: 8px; margin-top: 6px;">
                    <span class="rm-header-badge" style="display: inline-flex; align-items: center; gap: 6px; font-size: 0.78rem; color: {color}; background: {bg}; border: 1px solid {border}; padding: 4px 12px; border-radius: 999px; font-weight: 700;">
                        <span style="display:inline-block;width:7px;height:7px;border-radius:50%;background:{dot};"></span>
                        <span>{badge_text}</span>
                    </span>
                </div>
                """
            )
        with s_c2:
            def _on_lang_std():
                chosen = st.session_state.get("lang_selector_choice")
                new_lang = "ar" if chosen == "العربية" else "en"
                if new_lang != st.session_state.language:
                    st.session_state.language = new_lang

            cur_choice = "English" if lang == "en" else "العربية"
            if hasattr(st, "segmented_control"):
                st.segmented_control(
                    label=t("lang_toggle_label", lang),
                    options=["English", "العربية"],
                    default=cur_choice,
                    key="lang_selector_choice",
                    on_change=_on_lang_std,
                    label_visibility="collapsed",
                )
            else:
                st.radio(
                    label=t("lang_toggle_label", lang),
                    options=["English", "العربية"],
                    index=0 if lang == "en" else 1,
                    horizontal=True,
                    key="lang_selector_choice",
                    on_change=_on_lang_std,
                    label_visibility="collapsed",
                )


# -----------------------------------------------------------------------------
# Inject Scoped Bilingual RTL/LTR SaaS Styling (Single Source of Truth)
# -----------------------------------------------------------------------------
render_trusted_html(get_layout_css(lang, theme=st.session_state.ui_theme))

CATEGORY_MAP_AR = {
    "Electronics": "الإلكترونيات",
    "Accessories": "الإكسسوارات",
    "Fashion": "الأزياء",
    "Clothing": "الأزياء",
    "Home & Kitchen": "المنزل والمطبخ",
    "Beauty & Personal Care": "الجمال والعناية",
    "Sports & Outdoors": "الرياضة والأنشطة",
}


def format_dataset_date_span(df: pd.DataFrame, lang: str) -> str:
    """Formats the active date span cleanly based on actual dataframe timestamps."""
    if "date" not in df.columns:
        return t("ref_date_range_label", lang)
    try:
        dts = pd.to_datetime(df["date"], errors="coerce").dropna()
        if dts.empty:
            return t("ref_date_range_label", lang)
        min_d = dts.min()
        max_d = dts.max()
        if lang == "ar":
            arabic_months = [
                "", "يناير", "فبراير", "مارس", "أبريل", "مايو", "يونيو",
                "يوليو", "أغسطس", "سبتمبر", "أكتوبر", "نوفمبر", "ديسمبر"
            ]
            if min_d.year == max_d.year:
                if min_d.month == max_d.month:
                    return f"{min_d.day} - {max_d.day} {arabic_months[min_d.month]} {min_d.year}"
                return f"{min_d.day} {arabic_months[min_d.month]} - {max_d.day} {arabic_months[max_d.month]} {min_d.year}"
            return f"{min_d.day} {arabic_months[min_d.month]} {min_d.year} - {max_d.day} {arabic_months[max_d.month]} {max_d.year}"
        else:
            if min_d.year == max_d.year:
                if min_d.month == max_d.month:
                    return f"{min_d.strftime('%b %d')} - {max_d.strftime('%d, %Y')}"
                return f"{min_d.strftime('%b %d')} - {max_d.strftime('%b %d, %Y')}"
            return f"{min_d.strftime('%b %d, %Y')} - {max_d.strftime('%b %d, %Y')}"
    except Exception:
        return t("ref_date_range_label", lang)


def format_current_date(lang: str) -> str:
    """Formats today's date dynamically in Arabic or English."""
    today = date.today()
    if lang == "ar":
        arabic_days = ["الاثنين", "الثلاثاء", "الأربعاء", "الخميس", "الجمعة", "السبت", "الأحد"]
        arabic_months = [
            "", "يناير", "فبراير", "مارس", "أبريل", "مايو", "يونيو",
            "يوليو", "أغسطس", "سبتمبر", "أكتوبر", "نوفمبر", "ديسمبر"
        ]
        day_name = arabic_days[today.weekday()]
        month_name = arabic_months[today.month]
        return f"{day_name}، {today.day} {month_name} {today.year}"
    else:
        return today.strftime("%A, %d %B %Y")


def compute_period_metrics(df: pd.DataFrame, has_cost: bool) -> dict:
    """Computes exact mathematical ground-truth KPIs and period-over-period deltas."""
    net_revenue = float(df["line_revenue"].sum()) if "line_revenue" in df.columns else 0.0
    total_units = int(df["quantity"].sum()) if "quantity" in df.columns else 0
    total_orders = count_distinct_orders(df)

    net_profit = float(df["line_profit"].sum()) if (has_cost and "line_profit" in df.columns) else None
    margin_pct = (net_profit / net_revenue * 100.0) if (net_profit is not None and net_revenue > 0) else None
    total_cost = float((df["quantity"] * df["unit_cost"]).sum()) if (has_cost and "unit_cost" in df.columns and "quantity" in df.columns) else None

    deltas = {
        "revenue_pct": None,
        "profit_pct": None,
        "margin_diff": None,
        "orders_pct": None,
        "units_pct": None,
        "has_comparison": False,
        "periods": [],
    }

    if "date" in df.columns:
        try:
            temp_df = df.copy()
            temp_df["_dt"] = pd.to_datetime(temp_df["date"], errors="coerce")
            temp_df = temp_df.dropna(subset=["_dt"])
            temp_df["_period"] = temp_df["_dt"].dt.to_period("M")
            periods = sorted(temp_df["_period"].unique())
            deltas["periods"] = [str(p) for p in periods]

            if len(periods) >= 2:
                p_prev = periods[-2]
                p_curr = periods[-1]
                df_prev = temp_df[temp_df["_period"] == p_prev]
                df_curr = temp_df[temp_df["_period"] == p_curr]

                rev_prev = float(df_prev["line_revenue"].sum())
                rev_curr = float(df_curr["line_revenue"].sum())
                if rev_prev > 0:
                    deltas["revenue_pct"] = ((rev_curr - rev_prev) / rev_prev) * 100.0

                if has_cost and "line_profit" in df.columns:
                    prof_prev = float(df_prev["line_profit"].sum())
                    prof_curr = float(df_curr["line_profit"].sum())
                    if prof_prev > 0:
                        deltas["profit_pct"] = ((prof_curr - prof_prev) / prof_prev) * 100.0

                    if rev_prev > 0 and rev_curr > 0:
                        marg_prev = (prof_prev / rev_prev) * 100.0
                        marg_curr = (prof_curr / rev_curr) * 100.0
                        deltas["margin_diff"] = marg_curr - marg_prev

                orders_prev = count_distinct_orders(df_prev)
                orders_curr = count_distinct_orders(df_curr)
                if orders_prev > 0:
                    deltas["orders_pct"] = ((orders_curr - orders_prev) / orders_prev) * 100.0

                units_prev = float(df_prev["quantity"].sum())
                units_curr = float(df_curr["quantity"].sum())
                if units_prev > 0:
                    deltas["units_pct"] = ((units_curr - units_prev) / units_prev) * 100.0

                deltas["has_comparison"] = True
        except Exception:
            pass

    return {
        "net_revenue": net_revenue,
        "total_units": total_units,
        "total_orders": total_orders,
        "gross_profit": net_profit,
        "net_profit": net_profit,
        "margin_pct": margin_pct,
        "total_cost": total_cost,
        "deltas": deltas,
    }


def render_dynamic_execution_stepper(t_data: dict, lang: str) -> str:
    """Builds a genuine execution stepper based strictly on real tool calls that executed.
    
    If no tool calls occurred, returns empty string.
    """
    history = t_data.get("tool_calls_history", [])
    if not history:
        return ""

    tool_label_map = {
        "summarize_sales": {
            "title": {"en": "Sales Analysis", "ar": "تحليل المبيعات"},
            "sub": {"en": "Sales metrics computed", "ar": "تم تحليل أداء المبيعات حسب المعايير"},
        },
        "rank_products": {
            "title": {"en": "Product Ranking", "ar": "تصنيف المنتجات"},
            "sub": {"en": "Top products evaluated", "ar": "تم ترتيب المنتجات الأعلى أداءً"},
        },
        "compare_periods": {
            "title": {"en": "Cost & Period Comparison", "ar": "مقارنة التكاليف"},
            "sub": {"en": "Costs compared to previous period", "ar": "تمت مقارنة التكاليف مع الفترات السابقة"},
        },
        "detect_anomalies": {
            "title": {"en": "Anomaly Detection", "ar": "كشف الشذوذ"},
            "sub": {"en": "Statistical outliers checked", "ar": "تم فحص المعاملات الشاذة إحصائياً"},
        },
        "segment_sales": {
            "title": {"en": "Sales Segmentation", "ar": "تجزئة المبيعات"},
            "sub": {"en": "Dimensional breakdown evaluated", "ar": "تم تفكيك المبيعات حسب الأبعاد"},
        },
        "inspect_dataset": {
            "title": {"en": "Dataset Inspection", "ar": "فحص البيانات"},
            "sub": {"en": "Schema and columns verified", "ar": "تم التحقق من أعمدة وهيكل البيانات"},
        },
        "validate_dataset": {
            "title": {"en": "Dataset Validation", "ar": "تدقيق البيانات"},
            "sub": {"en": "Quality integrity passed", "ar": "تم تدقيق الجودة والأرقام"},
        },
        "generate_report": {
            "title": {"en": "Report Generation", "ar": "إنشاء التقرير"},
            "sub": {"en": "Executive report drafted", "ar": "تمت صياغة التقرير التنفيذي"},
        },
        "analyze_data": {
            "title": {"en": "Data Analysis", "ar": "تحليل البيانات"},
            "sub": {"en": "Dynamic metrics computed", "ar": "تم احتساب المؤشرات المطلوبة"},
        },
    }

    seen_tools = []
    for call in history:
        t_name = call.get("tool")
        if t_name and t_name not in seen_tools:
            seen_tools.append(t_name)

    if not seen_tools:
        return ""

    steps_html = []
    arrow = "←" if lang == "ar" else "➔"
    lang_key = "ar" if lang == "ar" else "en"

    for idx, t_name in enumerate(seen_tools):
        info = tool_label_map.get(t_name, {
            "title": {"en": t_name, "ar": t_name},
            "sub": {"en": "Tool executed successfully", "ar": "تم تنفيذ الأداة بنجاح"},
        })
        step_title = info["title"][lang_key]
        step_sub = info["sub"][lang_key]

        if idx > 0:
            steps_html.append(f'<div class="step-arrow">{arrow}</div>')

        steps_html.append(f"""
        <div class="step-box">
            <div style="color: #059669; display: flex; align-items: center;">{get_svg_icon('check_circle', size=17, color='#059669')}</div>
            <div>
                <div style="font-weight: 700; font-size: 0.82rem; color: #065f46;">{step_title}</div>
                <div style="font-size: 0.70rem; color: #64748b; line-height: 1.3;">{step_sub}</div>
            </div>
        </div>
        """)

    # Append explicit programmatic verification badge (NEVER show green verified for blocked/failed answers)
    if steps_html:
        v_status = t_data.get("verification_status")
        if v_status is None:
            if t_data.get("is_verified") is True:
                v_status = "VERIFIED"
            elif t_data.get("stop_reason") == "FINAL_ANSWER" and any(c.get("status") == "success" for c in history):
                v_status = "VERIFIED"
            else:
                v_status = "FAILED"

        if v_status == "VERIFIED":
            v_title = t("verify_status_verified", lang)
            v_sub = t("verify_status_verified_sub", lang)
            v_icon = get_svg_icon("check_circle", size=17, color="#059669")
            box_style = ""
            title_color = "#065f46"
        elif v_status == "PARTIAL":
            v_title = t("verify_status_partial", lang)
            v_sub = t("verify_status_partial_sub", lang)
            v_icon = get_svg_icon("alert_triangle", size=17, color="#d97706")
            box_style = "background: #fffbeb; border-color: #fde68a;"
            title_color = "#92400e"
        elif v_status == "BLOCKED":
            v_title = t("verify_status_blocked", lang)
            v_sub = t("verify_status_blocked_sub", lang)
            v_icon = get_svg_icon("x_circle", size=17, color="#dc2626")
            box_style = "background: #fef2f2; border-color: #fecaca;"
            title_color = "#991b1b"
        else:
            v_title = t("verify_status_failed", lang)
            v_sub = t("verify_status_failed_sub", lang)
            v_icon = get_svg_icon("x_circle", size=17, color="#dc2626")
            box_style = "background: #fef2f2; border-color: #fecaca;"
            title_color = "#991b1b"

        steps_html.append(f'<div class="step-arrow">{arrow}</div>')
        steps_html.append(f"""
        <div class="step-box" style="{box_style}">
            <div style="display: flex; align-items: center;">{v_icon}</div>
            <div>
                <div style="font-weight: 700; font-size: 0.82rem; color: {title_color};">{v_title}</div>
                <div style="font-size: 0.70rem; color: #64748b; line-height: 1.3;">{v_sub}</div>
            </div>
        </div>
        """)

    return f'<div class="execution-stepper">{"".join(steps_html)}</div>'


def render_user_execution_steps_html(t_data: dict, lang: str) -> str:
    """Renders user-friendly business execution steps with authentic execution status badges.
    
    Hides all technical tokens, MCP/stdio internals, and raw programming identifiers from end users.
    """
    history = t_data.get("tool_calls_history", [])
    if not history:
        return ""

    tool_info_map = {
        "inspect_dataset": {
            "title": {"ar": "فحص بنية وجودة البيانات", "en": "Dataset Structure Inspection"},
            "desc": {"ar": "التحقق من توفر الأعمدة ومطابقة الحقول الأساسية", "en": "Verified required schema and columns"},
        },
        "validate_dataset": {
            "title": {"ar": "تدقيق ومطابقة أرقام المبيعات", "en": "Sales Figures Validation"},
            "desc": {"ar": "مراجعة نطاقات الأسعار والكميات وسلامة السجلات", "en": "Validated numeric ranges and data integrity"},
        },
        "summarize_sales": {
            "title": {"ar": "تحليل وتلخيص المبيعات الإجمالية", "en": "Sales & Revenue Summary"},
            "desc": {"ar": "احتساب إجمالي الإيرادات والأرباح وهامش الربح بدقة", "en": "Calculated net revenue, profit, and margins"},
        },
        "rank_products": {
            "title": {"ar": "ترتيب وتصنيف أداء المنتجات", "en": "Product Performance Ranking"},
            "desc": {"ar": "تحديد المنتجات الأعلى مبيعاً والأكثر مساهمة في الأرباح", "en": "Ranked top-performing products by sales"},
        },
        "compare_periods": {
            "title": {"ar": "مقارنة الفترات وتحليل التكاليف", "en": "Period & Cost Comparison"},
            "desc": {"ar": "مقارنة الأداء بالفترات السابقة ورصد تباين التكاليف", "en": "Compared performance against prior period"},
        },
        "detect_anomalies": {
            "title": {"ar": "كشف الأنماط والقيم الشاذة", "en": "Anomaly & Pattern Detection"},
            "desc": {"ar": "رصد المعاملات غير المعتادة وفروقات الأسعار الإحصائية", "en": "Scanned for statistical outliers and unusual trends"},
        },
        "segment_sales": {
            "title": {"ar": "تجزئة المبيعات حسب الفئات", "en": "Sales Segmentation by Category"},
            "desc": {"ar": "تحليل توزيع المبيعات عبر الفئات ومجموعات المنتجات", "en": "Analyzed revenue distribution across categories"},
        },
        "generate_report": {
            "title": {"ar": "إعداد التقرير المالي التنفيذي", "en": "Executive Financial Report Drafting"},
            "desc": {"ar": "صياغة التقرير الإداري الشامل وتجهيزه للاعتماد", "en": "Drafted executive report and prepared for approval"},
        },
        "analyze_data": {
            "title": {"ar": "تحليل البيانات التفصيلي", "en": "Detailed Data Analysis"},
            "desc": {"ar": "استخراج المؤشرات المالية والتشغيلية حسب الفترة والأبعاد", "en": "Computed financial and operational metrics by period and dimensions"},
        },
    }

    status_badge_map = {
        "success": {
            "ar": '<span style="display:inline-flex;align-items:center;gap:4px;background:#ecfdf5;color:#065f46;border:1px solid #a7f3d0;padding:3px 10px;border-radius:20px;font-weight:700;font-size:0.75rem;">✓ مكتمل</span>',
            "en": '<span style="display:inline-flex;align-items:center;gap:4px;background:#ecfdf5;color:#065f46;border:1px solid #a7f3d0;padding:3px 10px;border-radius:20px;font-weight:700;font-size:0.75rem;">✓ Completed</span>',
        },
        "approval_required": {
            "ar": '<span style="display:inline-flex;align-items:center;gap:4px;background:#fefce8;color:#854d0e;border:1px solid #fef08a;padding:3px 10px;border-radius:20px;font-weight:700;font-size:0.75rem;">⏳ بانتظار الموافقة</span>',
            "en": '<span style="display:inline-flex;align-items:center;gap:4px;background:#fefce8;color:#854d0e;border:1px solid #fef08a;padding:3px 10px;border-radius:20px;font-weight:700;font-size:0.75rem;">⏳ Awaiting Approval</span>',
        },
        "denied": {
            "ar": '<span style="display:inline-flex;align-items:center;gap:4px;background:#f1f5f9;color:#475569;border:1px solid #cbd5e1;padding:3px 10px;border-radius:20px;font-weight:700;font-size:0.75rem;">✕ تم الرفض</span>',
            "en": '<span style="display:inline-flex;align-items:center;gap:4px;background:#f1f5f9;color:#475569;border:1px solid #cbd5e1;padding:3px 10px;border-radius:20px;font-weight:700;font-size:0.75rem;">✕ Denied</span>',
        },
        "error": {
            "ar": '<span style="display:inline-flex;align-items:center;gap:4px;background:#fef2f2;color:#991b1b;border:1px solid #fecaca;padding:3px 10px;border-radius:20px;font-weight:700;font-size:0.75rem;">✕ تعذر التنفيذ</span>',
            "en": '<span style="display:inline-flex;align-items:center;gap:4px;background:#fef2f2;color:#991b1b;border:1px solid #fecaca;padding:3px 10px;border-radius:20px;font-weight:700;font-size:0.75rem;">✕ Failed</span>',
        },
        "failure": {
            "ar": '<span style="display:inline-flex;align-items:center;gap:4px;background:#fef2f2;color:#991b1b;border:1px solid #fecaca;padding:3px 10px;border-radius:20px;font-weight:700;font-size:0.75rem;">✕ تعذر التنفيذ</span>',
            "en": '<span style="display:inline-flex;align-items:center;gap:4px;background:#fef2f2;color:#991b1b;border:1px solid #fecaca;padding:3px 10px;border-radius:20px;font-weight:700;font-size:0.75rem;">✕ Failed</span>',
        },
    }

    lang_k = "ar" if lang == "ar" else "en"
    rows_html = []
    task_recovered = (
        t_data.get("stop_reason") == "FINAL_ANSWER"
        and t_data.get("verification_status") in ("VERIFIED", "PARTIAL")
    )

    for step_num, item in enumerate(history, start=1):
        tool_raw = item.get("tool", "")
        status_raw = item.get("status", "success")

        info = tool_info_map.get(tool_raw, {
            "title": {"ar": f"إجراء تحليلي ({step_num})", "en": f"Analytical Action ({step_num})"},
            "desc": {"ar": "تم تنفيذ التحقق المعتمد", "en": "Verified analytical check executed"},
        })
        title = info["title"][lang_k]
        desc = info["desc"][lang_k]

        if status_raw in ("error", "failure") and task_recovered:
            badge = (
                '<span style="display:inline-flex;align-items:center;gap:4px;background:#fffbeb;color:#92400e;border:1px solid #fde68a;padding:3px 10px;border-radius:20px;font-weight:700;font-size:0.75rem;">↻ تم التجاوز والتعافي</span>'
                if lang_k == "ar"
                else '<span style="display:inline-flex;align-items:center;gap:4px;background:#fffbeb;color:#92400e;border:1px solid #fde68a;padding:3px 10px;border-radius:20px;font-weight:700;font-size:0.75rem;">↻ Recovered</span>'
            )
        else:
            badge = status_badge_map.get(status_raw, status_badge_map["success"])[lang_k]

        rows_html.append(f"""
        <div style="background: #ffffff; border: 1px solid #e8e5df; border-radius: 10px; padding: 10px 14px; margin-bottom: 7px; display: flex; align-items: center; justify-content: space-between; gap: 12px; flex-wrap: wrap;">
            <div style="display: flex; align-items: center; gap: 10px;">
                <div style="background: #ecfdf5; border: 1px solid #a7f3d0; width: 26px; height: 26px; border-radius: 50%; display: flex; align-items: center; justify-content: center; font-weight: 700; font-size: 0.78rem; color: #065f46;">
                    {step_num}
                </div>
                <div>
                    <div style="font-weight: 700; font-size: 0.85rem; color: #0f172a;">{title}</div>
                    <div style="font-size: 0.74rem; color: #64748b; margin-top: 1px;">{desc}</div>
                </div>
            </div>
            <div>
                {badge}
            </div>
        </div>
        """)

    return f'<div style="margin-top: 4px; margin-bottom: 4px;">{"".join(rows_html)}</div>'


# -----------------------------------------------------------------------------
# Top Header Bar & Language Switcher
# -----------------------------------------------------------------------------
cur_view = st.session_state.get("current_view_key", "overview")

if cur_view == "overview":
    active_date_span = t("ref_date_range_label", lang)
    _ds_meta_source = t("ds_badge_none", lang)
    active_ds_badge = f"""
    <span style="display: inline-flex; align-items: center; gap: 5px; font-size: 0.78rem; color: #52665F; background: #FFFFFF; border: 1px solid #DCE6E1; padding: 4px 11px; border-radius: 999px; font-weight: 600;">
        <span style="display:inline-block;width:7px;height:7px;border-radius:50%;background:#94a3b8;"></span>
        <span>{t('ds_badge_none', lang)}</span>
    </span>
    """
    _hdr_currency = "USD"
    if st.session_state.get("dataset_loaded", False):
        try:
            _ds = DatasetManager.get_dataset(st.session_state.session_id)
            _hdr_currency = getattr(_ds, "currency", "USD")
            if len(_ds.valid_df) > 0:
                active_date_span = format_dataset_date_span(_ds.valid_df, lang)
                if _ds.is_synthetic:
                    _ds_meta_source = t("ds_badge_demo", lang)
                    badge_bg, badge_border, badge_color, dot_color = "#FEF3C7", "#FDE68A", "#92400E", "#D97706"
                else:
                    _ds_meta_source = t("ds_badge_store", lang)
                    badge_bg, badge_border, badge_color, dot_color = "#EAF6F1", "#C8D9CF", "#064E3B", "#047857"
                active_ds_badge = f"""
                <span style="display: inline-flex; align-items: center; gap: 6px; font-size: 0.78rem; color: {badge_color}; background: {badge_bg}; border: 1px solid {badge_border}; padding: 4px 12px; border-radius: 999px; font-weight: 700;">
                    <span style="display:inline-block;width:7px;height:7px;border-radius:50%;background:{dot_color};"></span>
                    <span>{_ds_meta_source}</span>
                </span>
                """
        except Exception:
            pass

    header_col1, header_col2 = st.columns([5.2, 3.8])
    with header_col1:
        _meta_html = (
            f'<div class="overview-meta-line">{_ds_meta_source} · {active_date_span} · {_hdr_currency}</div>'
            if st.session_state.get("dataset_loaded", False)
            else ""
        )
        render_trusted_html(
            f"""
            <div style="padding: 2px 0 6px 0; direction: {'rtl' if lang == 'ar' else 'ltr'}; text-align: {'right' if lang == 'ar' else 'left'};">
                <h1 style="margin: 0; font-size: 1.72rem; font-weight: 800; color: #142C25; letter-spacing: -0.02em; line-height: 1.2;">
                    {t('ref_performance_title', lang)}
                </h1>
                <div style="color: #52665F; font-size: 0.90rem; margin-top: 4px; font-weight: 500;">
                    {t('ref_performance_subtitle', lang)}
                </div>
                {_meta_html}
            </div>
            """
        )
    with header_col2:
        top_sub_c1, top_sub_c2 = st.columns([1.8, 2.0])
        with top_sub_c1:
            render_trusted_html(
                f"""
                <div style="display: flex; align-items: center; justify-content: flex-end; gap: 8px; margin-top: 6px; flex-wrap: wrap;">
                    {active_ds_badge}
                </div>
                """
            )
        with top_sub_c2:
            def on_language_toggle():
                chosen = st.session_state.get("lang_selector_choice")
                new_lang = "ar" if chosen == "العربية" else "en"
                if new_lang != st.session_state.language:
                    st.session_state.language = new_lang

            cur_choice = "English" if lang == "en" else "العربية"
            if hasattr(st, "segmented_control"):
                st.segmented_control(
                    label=t("lang_toggle_label", lang),
                    options=["English", "العربية"],
                    default=cur_choice,
                    key="lang_selector_choice",
                    on_change=on_language_toggle,
                    label_visibility="collapsed",
                )
            else:
                st.radio(
                    label=t("lang_toggle_label", lang),
                    options=["English", "العربية"],
                    index=0 if lang == "en" else 1,
                    horizontal=True,
                    key="lang_selector_choice",
                    on_change=on_language_toggle,
                    label_visibility="collapsed",
                )
elif cur_view == "agent":
    _agent_ds_label = t("ds_badge_none", lang)
    _agent_ds_span = t("ref_date_range_label", lang)
    _agent_badge_bg, _agent_badge_border, _agent_badge_color, _agent_dot = "#FFFFFF", "#DCE6E1", "#52665F", "#94a3b8"
    if st.session_state.get("dataset_loaded", False):
        try:
            _ads = DatasetManager.get_dataset(st.session_state.session_id)
            if len(_ads.valid_df) > 0:
                _agent_ds_span = format_dataset_date_span(_ads.valid_df, lang)
                if _ads.is_synthetic:
                    _agent_ds_label = t("ds_badge_demo", lang)
                    _agent_badge_bg, _agent_badge_border, _agent_badge_color, _agent_dot = "#FEF3C7", "#FDE68A", "#92400E", "#D97706"
                else:
                    _agent_ds_label = t("ds_badge_store", lang)
                    _agent_badge_bg, _agent_badge_border, _agent_badge_color, _agent_dot = "#EAF6F1", "#C8D9CF", "#064E3B", "#047857"
        except Exception:
            pass

    header_col1, header_col2 = st.columns([5.2, 3.8])
    with header_col1:
        _agent_meta = f"{_agent_ds_label} · {_agent_ds_span}" if st.session_state.get("dataset_loaded", False) else t("ref_analyst_subtitle", lang)
        render_trusted_html(
            f"""
            <div style="padding: 2px 0 6px 0; direction: {'rtl' if lang == 'ar' else 'ltr'}; text-align: {'right' if lang == 'ar' else 'left'};">
                <h1 style="margin: 0; font-size: 1.72rem; font-weight: 800; color: #142C25; letter-spacing: -0.02em; line-height: 1.2;">
                    {t('ref_analyst_title', lang)}
                </h1>
                <div style="color: #52665F; font-size: 0.88rem; margin-top: 4px; font-weight: 500;">
                    {_agent_meta}
                </div>
            </div>
            """
        )
    with header_col2:
        top_sub_c1, top_sub_c2 = st.columns([1.8, 2.0])
        with top_sub_c1:
            render_trusted_html(
                f"""
                <div style="display: flex; align-items: center; justify-content: flex-end; gap: 8px; margin-top: 6px;">
                    <span style="display: inline-flex; align-items: center; gap: 6px; font-size: 0.78rem; color: {_agent_badge_color}; background: {_agent_badge_bg}; border: 1px solid {_agent_badge_border}; padding: 4px 12px; border-radius: 999px; font-weight: 700;">
                        <span style="display:inline-block;width:7px;height:7px;border-radius:50%;background:{_agent_dot};"></span>
                        <span>{_agent_ds_label}</span>
                    </span>
                </div>
                """
            )
        with top_sub_c2:
            def on_language_toggle_agent():
                chosen = st.session_state.get("lang_selector_choice")
                new_lang = "ar" if chosen == "العربية" else "en"
                if new_lang != st.session_state.language:
                    st.session_state.language = new_lang

            cur_choice = "English" if lang == "en" else "العربية"
            if hasattr(st, "segmented_control"):
                st.segmented_control(
                    label=t("lang_toggle_label", lang),
                    options=["English", "العربية"],
                    default=cur_choice,
                    key="lang_selector_choice",
                    on_change=on_language_toggle_agent,
                    label_visibility="collapsed",
                )
            else:
                st.radio(
                    label=t("lang_toggle_label", lang),
                    options=["English", "العربية"],
                    index=0 if lang == "en" else 1,
                    horizontal=True,
                    key="lang_selector_choice",
                    on_change=on_language_toggle_agent,
                    label_visibility="collapsed",
                )
elif cur_view == "dataset":
    _render_standard_view_header(t("ref_governance_title", lang), t("ref_governance_subtitle", lang))
elif cur_view == "reports":
    _render_standard_view_header(t("reports_title", lang), t("reports_subtitle", lang))
elif cur_view == "memory":
    _render_standard_view_header(t("history_title", lang), t("history_subtitle", lang))
elif cur_view == "settings":
    _render_standard_view_header(t("settings_title", lang), t("settings_subtitle", lang))
elif cur_view == "help":
    _render_standard_view_header(t("help_title", lang), t("help_subtitle", lang))
else:
    header_col1, header_col2 = st.columns([4.5, 3.5])
    with header_col1:
        render_trusted_html(
            f"""
            <div class="brand-badge" style="padding: 2px 0 8px 0;">
                <div class="brand-logo-wrap">
                    {get_svg_icon('brand_sprout', size=24, color='#059669')}
                </div>
                <div>
                    <div style="font-size: 1.25rem; font-weight: 800; color: #0f172a; line-height: 1.2;">RetailMind AI</div>
                    <div style="color: #64748b; font-size: 0.78rem;">{t('ref_brand_tagline', lang)}</div>
                </div>
            </div>
            """
        )
    with header_col2:
        top_sub_c1, top_sub_c2 = st.columns([1.5, 1.5])
        with top_sub_c1:
            render_trusted_html(
                f"""
                <div class="status-badge badge-success" style="margin-top: 6px;">
                    <span style="display: inline-block; width: 7px; height: 7px; border-radius: 50%; background: #10b981;"></span>
                    <span>{t('ref_store_status', lang)}</span>
                </div>
                """
            )
        with top_sub_c2:
            def on_language_toggle_other():
                chosen = st.session_state.get("lang_selector_choice")
                new_lang = "ar" if chosen == "العربية" else "en"
                if new_lang != st.session_state.language:
                    st.session_state.language = new_lang

            cur_choice = "English" if lang == "en" else "العربية"
            if hasattr(st, "segmented_control"):
                st.segmented_control(
                    label=t("lang_toggle_label", lang),
                    options=["English", "العربية"],
                    default=cur_choice,
                    key="lang_selector_choice",
                    on_change=on_language_toggle_other,
                    label_visibility="collapsed",
                )
            else:
                st.radio(
                    label=t("lang_toggle_label", lang),
                    options=["English", "العربية"],
                    index=0 if lang == "en" else 1,
                    horizontal=True,
                    key="lang_selector_choice",
                    on_change=on_language_toggle_other,
                    label_visibility="collapsed",
                )


# -----------------------------------------------------------------------------
# Dataset Helper Functions
# -----------------------------------------------------------------------------
def _reset_dataset_bound_ui_state(new_fingerprint: str) -> None:
    """Clears stale chat, pending approvals, and report state when switching datasets."""
    prev_fp = st.session_state.get("dataset_fingerprint")
    if prev_fp and prev_fp != new_fingerprint:
        st.session_state.pending_approval = None
        st.session_state.last_generated_report = None
        st.session_state.staged_prompt = None
        st.session_state.chat_history = []


def remove_active_dataset(state: Any) -> None:
    """Removes only the temporary session snapshot and resets dataset-bound UI state.

    Preserves original user files, generated reports, and SQLite memory/audit records.
    """
    sess_id = state.get("session_id")
    if sess_id:
        try:
            DatasetManager.clear_session(sess_id)
        except Exception:
            DatasetManager._sessions.pop(sess_id, None)
    state["dataset_loaded"] = False
    state["active_csv_path"] = None
    state["active_filename"] = "None"
    state["dataset_fingerprint"] = ""
    state["chat_history"] = []
    state["pending_approval"] = None
    state["last_generated_report"] = None
    state["staged_prompt"] = None
    state["pending_column_mapping_upload"] = None
    state["pending_replace_upload"] = None
    state["confirm_remove_dataset_pending"] = False
    state["last_processed_upload_sig"] = None
    state["uploader_key_nonce"] = int(state.get("uploader_key_nonce", 0)) + 1


def export_safe_csv_bytes(df: pd.DataFrame) -> bytes:
    """Exports DataFrame to UTF-8-SIG CSV with spreadsheet formula-injection neutralization."""
    if df is None or len(df.columns) == 0:
        return b""
    safe_df = df.copy()
    for col in safe_df.columns:
        if pd.api.types.is_string_dtype(safe_df[col]) or pd.api.types.is_object_dtype(safe_df[col]):
            def _neutralize(val: Any) -> Any:
                if val is None or (isinstance(val, float) and pd.isna(val)):
                    return val
                s = str(val)
                if s and s[0] in ("=", "+", "-", "@", "\t", "\r"):
                    # Keep plain negative numbers intact if numeric, neutralize anything else
                    try:
                        float(s)
                        return s
                    except ValueError:
                        return "'" + s
                return s
            safe_df[col] = safe_df[col].map(_neutralize)
    return safe_df.to_csv(index=False).encode("utf-8-sig")


def build_quarantined_preview_df(dataset: ProcessedDataset, lang: str) -> pd.DataFrame:
    """Attaches localized rejection reasons from ValidationIssue records to quarantined rows."""
    q_df = getattr(dataset, "quarantined_df", pd.DataFrame()).copy()
    if len(q_df) == 0:
        return q_df
    reasons_by_idx: Dict[int, List[str]] = {}
    for iss in getattr(dataset, "issues", []) or []:
        r_idx = getattr(iss, "row_index", None)
        msg = getattr(iss, "message", "") or getattr(iss, "issue_type", "INVALID")
        if r_idx is not None:
            reasons_by_idx.setdefault(int(r_idx), []).append(str(msg))
    reason_col = t("data_rejection_reason_col", lang)
    q_df[reason_col] = [
        " | ".join(reasons_by_idx.get(int(idx), ["INVALID_ROW"]))
        for idx in q_df.index
    ]
    return q_df


def format_history_summary_for_user(raw_summary: str, target_lang: str) -> str:
    """Formats stored verified summary for end-users without exposing IDs, fingerprints, or tool names."""
    txt = re.sub(r"\[(?:Session|Dataset)=[^\]]+\]\s*", "", str(raw_summary or ""))
    txt = re.sub(r"\[Tool=[^\]]*?(?:,\s*)?", "[", txt)
    txt = re.sub(r"\[\s*\]", "", txt)
    if target_lang == "ar":
        replacements = [
            ("Sales Summary", "ملخص المبيعات"),
            ("Product Rankings", "ترتيب المنتجات"),
            ("Period Comparison", "مقارنة الفترات"),
            ("Anomalies", "القيم الشاذة"),
            ("Segmentation", "تحليل الشرائح"),
            ("Dataset Inspection", "فحص البيانات"),
            ("Dataset Validation", "التحقق من البيانات"),
            ("Dynamic Analysis", "تحليل مخصص"),
            ("Report Generated", "تم إنشاء التقرير"),
            ("GrossProfit=UNAVAILABLE", "إجمالي الربح=غير متوفر"),
            ("GrossProfit=", "إجمالي الربح="),
            ("Period=", "الفترة="),
            ("Currency=", "العملة="),
            ("Orders=", "الطلبات="),
            ("Units=", "الوحدات="),
            ("Revenue=", "الإيرادات="),
            ("Margin=", "الهامش="),
            ("Returns(", "المرتجعات("),
            ("Count=", "العدد="),
            ("Share=", "الحصة="),
        ]
        for old_s, new_s in replacements:
            txt = txt.replace(old_s, new_s)
    return txt.strip().replace("$", r"\$")


def load_dataset_from_path(file_path: Path, filename: str) -> ProcessedDataset:
    processed = DatasetManager.register_dataset(
        st.session_state.session_id, file_path, user_id=st.session_state.user_id
    )
    _reset_dataset_bound_ui_state(processed.fingerprint)
    st.session_state.dataset_loaded = True
    st.session_state.active_csv_path = processed.snapshot_path
    st.session_state.active_filename = filename
    st.session_state.dataset_fingerprint = processed.fingerprint
    return processed


def load_dataset_from_bytes(
    file_bytes: bytes,
    filename: str,
    auth_token: Optional[str] = None,
    column_mapping: Optional[Dict[str, str]] = None,
) -> ProcessedDataset:
    if not str(filename).lower().endswith(".csv"):
        raise ValueError("Unsupported file type: only .csv files are allowed.")
    if len(file_bytes) > 10 * 1024 * 1024:
        raise ValueError("File exceeds 10 MB maximum allowed upload size.")
    df = None
    last_err: Optional[Exception] = None
    for enc in ("utf-8-sig", "utf-8", "cp1256", "latin-1"):
        try:
            df = pd.read_csv(io.BytesIO(file_bytes), encoding=enc, dtype=str)
            break
        except UnicodeDecodeError as exc:
            last_err = exc
    if df is None:
        if last_err:
            raise last_err
        df = pd.read_csv(io.BytesIO(file_bytes), encoding="utf-8", dtype=str)
    effective_token = auth_token or st.session_state.get("local_dev_token")
    req_headers = getattr(getattr(st, "context", None), "headers", None)
    processed = DatasetManager.register_dataset(
        st.session_state.session_id,
        df,
        user_id=st.session_state.user_id,
        auth_token=effective_token,
        request_headers=req_headers,
        column_mapping=column_mapping,
    )
    _reset_dataset_bound_ui_state(processed.fingerprint)
    st.session_state.dataset_loaded = True
    st.session_state.active_csv_path = processed.snapshot_path
    st.session_state.active_filename = filename
    st.session_state.dataset_fingerprint = processed.fingerprint
    st.session_state.pop("pending_column_mapping_upload", None)
    st.session_state.pop("pending_replace_upload", None)
    return processed


if st.query_params.get("load_sample") == "1" and not st.session_state.dataset_loaded:
    sample_csv = WORKSPACE_ROOT / "sample_data" / "synthetic_sales.csv"
    if sample_csv.exists():
        try:
            load_dataset_from_path(sample_csv, "synthetic_sales.csv")
        except Exception:
            pass


# -----------------------------------------------------------------------------
# Sidebar Navigation & System Controls
# -----------------------------------------------------------------------------
is_dev = check_developer_authorization()
view_keys = MERCHANT_VIEWS + DEVELOPER_VIEWS if is_dev else MERCHANT_VIEWS

@lru_cache(maxsize=8)
def _load_ui_asset_b64(filename: str) -> str:
    """Reads a static UI image from src/retailmind/ui/assets as base64."""
    asset_path = WORKSPACE_ROOT / "src" / "retailmind" / "ui" / "assets" / filename
    if not asset_path.is_file():
        return ""
    return base64.b64encode(asset_path.read_bytes()).decode("ascii")


with st.sidebar:
    _logo_b64 = _load_ui_asset_b64("logo-mark.png")
    _logo_img_html = (
        f'<img src="data:image/png;base64,{_logo_b64}" alt="RetailMind AI" '
        'style="width: 48px; height: 48px; border-radius: 10px; background: #ffffff; object-fit: contain; padding: 3px; flex-shrink: 0;" />'
        if _logo_b64
        else f'<div style="width: 48px; height: 48px; border-radius: 10px; background: #ffffff; display: inline-flex; align-items: center; justify-content: center; flex-shrink: 0;">{get_svg_icon("brand_leaf", size=24, color="#047857")}</div>'
    )
    render_trusted_html(
        f"""
        <div style="display: flex; align-items: center; gap: 10px; padding: 2px 2px 10px 2px; border-bottom: 1px solid rgba(255, 255, 255, 0.14); margin-bottom: 8px;">
            {_logo_img_html}
            <div>
                <div style="font-size: 1.15rem; font-weight: 800; color: #ffffff; letter-spacing: -0.01em; line-height: 1.2;">RetailMind <span style="color: #72e9ae;">AI</span></div>
                <div style="color: #bbd9cf; font-size: 0.72rem; font-weight: 500; margin-top: 2px;">{t('ref_brand_tagline', lang)}</div>
            </div>
        </div>
        """
    )

    # NAV-01: Clean business status in header
    render_trusted_html(
        f"""
        <div style='margin-bottom: 12px; display: flex; align-items: center; gap: 8px;'>
            <span style='display: inline-flex; align-items: center; gap: 6px; font-size: 0.78rem; font-weight: 600; padding: 5px 12px; border-radius: 999px; background: rgba(255, 255, 255, 0.1); border: 1px solid rgba(255, 255, 255, 0.18); color: #e2f3ed;'>{t('ref_sidebar_ai_status', lang)}</span>
        </div>
        """
    )

    # NAV-05: Visual partition into Merchant Operations & Developer Console
    nav_labels = {
        "en": {
            "overview": "Overview Dashboard",
            "agent": "AI Sales Agent",
            "dataset": "Store Data",
            "reports": "Reports",
            "memory": "Analysis History",
            "settings": "Settings",
            "help": "Help & Support",
            "audit": "🛡️ Security & Audit Trail",
        },
        "ar": {
            "overview": "الرئيسية",
            "agent": "المحلل الذكي",
            "dataset": "بيانات المتجر",
            "reports": "التقارير",
            "memory": "سجل التحليلات",
            "settings": "الإعدادات",
            "help": "المساعدة والدعم",
            "audit": "🛡️ سجل التدقيق والأمان",
        },
    }

    cur_view = st.session_state.get("current_view_key", "overview")
    _nav_widget_key = f"nav_radio_widget_{lang}"
    if _nav_widget_key not in st.session_state or st.session_state[_nav_widget_key] not in view_keys:
        st.session_state[_nav_widget_key] = cur_view if cur_view in view_keys else view_keys[0]

    def on_nav_change():
        chosen_view = st.session_state.get(f"nav_radio_widget_{st.session_state.language}", "overview")
        st.session_state.current_view_key = chosen_view
        try:
            st.query_params["view"] = chosen_view
        except Exception:
            pass

    render_trusted_html(
        f"<div style='font-size: 0.72rem; font-weight: 700; color: #94a3b8; text-transform: uppercase; letter-spacing: 0.05em; margin: 4px 0 6px 4px;'>{t('ref_nav_ops', lang)}</div>"
    )

    selected_view = st.radio(
        t("nav_menu", lang),
        view_keys,
        format_func=lambda k: nav_labels[lang].get(k, k),
        label_visibility="collapsed",
        key=_nav_widget_key,
        on_change=on_nav_change,
    )

    if cur_view in DEVELOPER_VIEWS and not is_dev:
        active_view = cur_view
    else:
        active_view = selected_view
        st.session_state.current_view_key = active_view

    if is_dev:
        render_trusted_html(
            f"""
            <div style='margin-top: 6px; padding: 6px 10px; background: rgba(16, 185, 129, 0.20); border: 1px solid #34d399; border-radius: 8px; font-size: 0.74rem; color: #ecfdf5; font-weight: 700; display: flex; align-items: center; gap: 6px;'>
                <span>🛠️</span>
                <span>{t('dev_section_title', lang)}</span>
            </div>
            """
        )

    st.markdown("<div style='height: 8px;'></div>", unsafe_allow_html=True)

    # Technical session dataset, advanced diagnostics, and memory/permission status
    # are kept out of the regular merchant sidebar:
    # - Active session dataset lives in Store Data (`dataset` view)
    # - Memory & Permissions live in Settings (`settings` view)
    # - Advanced Diagnostics & Security remain gated inside Developer Mode ONLY
    if is_dev:
        with st.expander(f"⚙️ {t('ref_advanced_diagnostics', lang)}", expanded=False):
            render_trusted_html(
                f"""
                <div style='margin-bottom: 12px; display: flex; flex-wrap: wrap; gap: 5px;'>
                    <span class='status-badge badge-success'>{t('status_model', lang)}</span>
                    <span class='status-badge badge-info'>{t('status_mcp', lang)}</span>
                    <span class='status-badge badge-warning'>{t('status_policy', lang)}</span>
                </div>
                """
            )
            st.markdown(f"**{t('guardrails_header', lang)}**")
            st.caption(t("lbl_session", lang, session=st.session_state.session_id))
            st.caption(t("lbl_user", lang, user=st.session_state.user_id))
            st.caption(t("lbl_budget_cap", lang, cap=settings.budget_per_task_usd))
            st.caption(t("lbl_max_turns", lang, turns=settings.max_turns))
            st.markdown("---")
            st.success(t("dev_badge_active", lang))
            if st.button(t("dev_btn_lock", lang), use_container_width=True, key="btn_revoke_dev_sidebar"):
                st.session_state.local_dev_token = None
                st.session_state.current_view_key = "overview"
                try:
                    st.query_params["view"] = "overview"
                except Exception:
                    pass
                st.rerun()

    # Sidebar Footer: Flex spacer pins Logout cleanly at the bottom of the sidebar
    render_trusted_html(
        "<span class='rm-sidebar-spacer'></span>"
        "<div style='margin-top: 8px; padding-top: 12px; border-top: 1px solid rgba(255, 255, 255, 0.14);'></div>"
    )
    if not st.session_state.get("confirm_logout_pending", False):
        if st.button(t("sidebar_logout_btn", lang), icon=":material/logout:", use_container_width=True, key="btn_sidebar_logout"):
            st.session_state.confirm_logout_pending = True
            st.rerun()
    else:
        st.warning(t("sidebar_logout_confirm_msg", lang))
        _lo_c1, _lo_c2 = st.columns(2)
        def _on_confirm_logout():
            terminate_session_state(st.session_state)
            try:
                st.query_params.clear()
            except Exception:
                pass

        with _lo_c1:
            st.button(
                t("sidebar_logout_confirm_yes", lang),
                type="primary",
                use_container_width=True,
                key="btn_sidebar_logout_confirm",
                on_click=_on_confirm_logout,
            )
        with _lo_c2:
            if st.button(t("sidebar_logout_confirm_no", lang), use_container_width=True, key="btn_sidebar_logout_cancel"):
                st.session_state.confirm_logout_pending = False
                st.rerun()


# -----------------------------------------------------------------------------
# Date Context Bar (Rendered for data/report views only — excluded from overview, agent, settings, help)
# -----------------------------------------------------------------------------
if active_view not in ["overview", "agent", "settings", "help"] and (active_view not in DEVELOPER_VIEWS or check_developer_authorization()):
    render_trusted_html(
        f"""
        <div style="display: flex; align-items: center; justify-content: space-between; margin-bottom: 16px; flex-wrap: wrap; gap: 8px;">
            <div style="display: flex; align-items: center; gap: 8px;">
                <div class="header-date-pill" style="display: inline-flex; align-items: center; gap: 6px; background: #f8fafc; border: 1px solid #e2e8f0; padding: 5px 12px; border-radius: 20px; font-size: 0.78rem; color: #64748b;">
                    {get_svg_icon('calendar', size=14, color='#64748b')}
                    <span>{format_current_date(lang)}</span>
                </div>
            </div>
            <div style="display: flex; align-items: center; gap: 10px;">
                <div style="display: inline-flex; align-items: center; gap: 5px; font-size: 0.75rem; color: #64748b;">
                    <span style="display:inline-block;width:7px;height:7px;border-radius:50%;background:#10b981;"></span>
                    <span>{t('ref_last_updated_today', lang)}</span>
                </div>
                <div class="header-date-pill">
                    {get_svg_icon('clock', size=13, color='#64748b')}
                    <span style="font-size:0.75rem;">{t('ref_date_range_label', lang)}</span>
                </div>
            </div>
        </div>
        """
    )


# -----------------------------------------------------------------------------
# View 1: 📊 Overview Dashboard (1:1 with Reference Image 3)
# -----------------------------------------------------------------------------
if active_view == "overview":
    if not st.session_state.dataset_loaded:
        _welcome_art_b64 = _load_ui_asset_b64("welcome-illustration.png")
        _welcome_art_html = (
            f'<img src="data:image/png;base64,{_welcome_art_b64}" alt="RetailMind AI" class="welcome-art-img" />'
            if _welcome_art_b64
            else ""
        )
        render_trusted_html(
            f"""
            <div class="welcome-hero-card">
                <div class="welcome-hero-grid">
                    <div>
                        <span class="welcome-eyebrow">{t('onboarding_eyebrow', lang)}</span>
                        <h1 class="welcome-title">{t('onboarding_welcome_title', lang)}</h1>
                        <p class="welcome-subtitle">{t('onboarding_welcome_subtitle', lang)}</p>
                    </div>
                    <div class="welcome-art-wrap">
                        {_welcome_art_html}
                    </div>
                </div>
            </div>
            """
        )

        is_trusted_local = is_trusted_local_session()
        sample_csv_path = WORKSPACE_ROOT / "sample_data" / "synthetic_sales.csv"

        ob_col1, ob_col2 = st.columns([1, 1])
        if is_trusted_local:
            # In Trusted Local mode, Primary action is Upload Store File
            with ob_col1:
                st.button(
                    t("btn_onboarding_goto_upload", lang),
                    type="primary",
                    use_container_width=True,
                    key="btn_ob_upload",
                    on_click=_navigate_to_view,
                    args=("dataset",),
                )
            with ob_col2:
                if sample_csv_path.exists():
                    if st.button(t("btn_onboarding_load_sample", lang), type="secondary", use_container_width=True, key="btn_ob_sample"):
                        with st.spinner(t("spinner_load_sample", lang)):
                            load_dataset_from_path(sample_csv_path, "synthetic_sales.csv")
                            st.rerun()
            _mode_notice = t("onboarding_mode_hint_local", lang)
        else:
            # In Public Demo mode, Primary action is Try Sample Data
            with ob_col1:
                if sample_csv_path.exists():
                    if st.button(t("btn_onboarding_load_sample", lang), type="primary", use_container_width=True, key="btn_ob_sample"):
                        with st.spinner(t("spinner_load_sample", lang)):
                            load_dataset_from_path(sample_csv_path, "synthetic_sales.csv")
                            st.rerun()
            with ob_col2:
                st.button(
                    t("btn_onboarding_goto_upload", lang),
                    type="secondary",
                    use_container_width=True,
                    key="btn_ob_upload",
                    on_click=_navigate_to_view,
                    args=("dataset",),
                )
            _mode_notice = t("onboarding_mode_hint_demo", lang)

        render_trusted_html(
            f"""
            <div class="welcome-mode-note">{_mode_notice}</div>
            <div class="welcome-features-grid">
                <div class="welcome-feature-card">
                    <div class="welcome-feature-icon">{get_svg_icon('file_up', size=20, color='#047857')}</div>
                    <div style="font-weight: 700; font-size: 0.98rem; color: #142C25; margin-bottom: 6px;">{t('onboarding_step1_title', lang)}</div>
                    <div style="font-size: 0.85rem; color: #52665F; line-height: 1.55;">{t('onboarding_step1_desc', lang)}</div>
                </div>
                <div class="welcome-feature-card">
                    <div class="welcome-feature-icon">{get_svg_icon('dashboard', size=20, color='#047857')}</div>
                    <div style="font-weight: 700; font-size: 0.98rem; color: #142C25; margin-bottom: 6px;">{t('onboarding_step2_title', lang)}</div>
                    <div style="font-size: 0.85rem; color: #52665F; line-height: 1.55;">{t('onboarding_step2_desc', lang)}</div>
                </div>
                <div class="welcome-feature-card">
                    <div class="welcome-feature-icon">{get_svg_icon('bot', size=20, color='#047857')}</div>
                    <div style="font-weight: 700; font-size: 0.98rem; color: #142C25; margin-bottom: 6px;">{t('onboarding_step3_title', lang)}</div>
                    <div style="font-size: 0.85rem; color: #52665F; line-height: 1.55;">{t('onboarding_step3_desc', lang)}</div>
                </div>
            </div>
            """
        )
    else:
        dataset = DatasetManager.get_dataset(st.session_state.session_id)
        raw_df = dataset.valid_df

        if len(raw_df) == 0:
            st.error(t("err_zero_rows", lang))
        else:
            # 0. Real Period Filter (All data or specific YYYY-MM month from dataset)
            available_months = []
            if "date" in raw_df.columns:
                _parsed_dts = pd.to_datetime(raw_df["date"], errors="coerce").dropna()
                if not _parsed_dts.empty:
                    available_months = sorted(_parsed_dts.dt.to_period("M").astype(str).unique().tolist())

            period_options = ["ALL"] + available_months
            if "overview_selected_period" not in st.session_state or st.session_state.overview_selected_period not in period_options:
                st.session_state.overview_selected_period = "ALL"

            p_col1, p_col2 = st.columns([3.5, 1.5])
            with p_col2:
                selected_period = st.selectbox(
                    t("ref_period_label", lang),
                    options=period_options,
                    index=period_options.index(st.session_state.overview_selected_period),
                    format_func=lambda v: t("ref_period_all", lang) if v == "ALL" else v,
                    key=f"overview_period_filter_{lang}",
                )
                st.session_state.overview_selected_period = selected_period

            if selected_period != "ALL" and "date" in raw_df.columns:
                _dt_series = pd.to_datetime(raw_df["date"], errors="coerce")
                df = raw_df[_dt_series.dt.to_period("M").astype(str) == selected_period].copy()
            else:
                df = raw_df

            if len(df) == 0:
                st.info(t("err_zero_rows", lang))
            else:
                # 1. 4 Responsive KPI Cards (Reference Overview Order: Net Sales, Gross Profit, Gross Margin, Orders)
                metrics = compute_period_metrics(df, dataset.has_cost_data)
                net_revenue = metrics["net_revenue"]
                total_units = metrics["total_units"]
                total_orders = metrics["total_orders"]
                net_profit = metrics["net_profit"]
                margin_pct = metrics["margin_pct"]
                total_cost = metrics["total_cost"]
                deltas = metrics["deltas"]

                _ov_curr = getattr(dataset, "currency", "USD")
                card_rev_val = format_currency_amount(net_revenue, _ov_curr)
                card_orders_val = f"{total_orders:,}"
                card_profit_val = format_currency_amount(net_profit, _ov_curr) if net_profit is not None else t("kpi_profit_unavail", lang)
                card_margin_val = f"{margin_pct:.1f}%" if margin_pct is not None else t("kpi_margin_na", lang)
                aov_val = (net_revenue / total_orders) if total_orders > 0 else 0.0

                if deltas["has_comparison"] and deltas["revenue_pct"] is not None:
                    pct = deltas["revenue_pct"]
                    sign = "+" if pct >= 0 else ""
                    cls = "kpi-delta-pos" if pct >= 0 else "kpi-delta-neg"
                    arr = "▲" if pct >= 0 else "▼"
                    revenue_footer = f'<span class="{cls}">{arr} {sign}{pct:.1f}% {t("ref_compared_prev_period", lang)}</span>'
                else:
                    revenue_footer = f'<span class="kpi-delta-pos">{t("ref_completed_sales", lang, count=total_orders)}</span>'

                if deltas["has_comparison"] and deltas["profit_pct"] is not None:
                    pct = deltas["profit_pct"]
                    sign = "+" if pct >= 0 else ""
                    cls = "kpi-delta-pos" if pct >= 0 else "kpi-delta-neg"
                    arr = "▲" if pct >= 0 else "▼"
                    profit_footer = f'<span class="{cls}">{arr} {sign}{pct:.1f}% {t("ref_compared_prev_period", lang)}</span>'
                elif total_cost is not None:
                    profit_footer = f'<span class="kpi-delta-neutral">{t("ref_total_cost_sub", lang, cost=format_currency_amount(total_cost, _ov_curr))}</span>'
                else:
                    profit_footer = f'<span class="kpi-delta-neutral">{t("kpi_profit_delta_unavail", lang)}</span>'

                if deltas["has_comparison"] and deltas["margin_diff"] is not None:
                    diff = deltas["margin_diff"]
                    sign = "+" if diff >= 0 else ""
                    cls = "kpi-delta-pos" if diff >= 0 else "kpi-delta-neg"
                    arr = "▲" if diff >= 0 else "▼"
                    margin_footer = f'<span class="{cls}">{arr} {sign}{diff:.1f}% {t("ref_compared_prev_period", lang)}</span>'
                else:
                    margin_footer = f'<span class="kpi-delta-neutral">{t("ref_margin_ground_truth", lang)}</span>'

                if deltas["has_comparison"] and deltas["units_pct"] is not None:
                    pct = deltas["units_pct"]
                    sign = "+" if pct >= 0 else ""
                    cls = "kpi-delta-pos" if pct >= 0 else "kpi-delta-neg"
                    arr = "▲" if pct >= 0 else "▼"
                    orders_footer = f'<span class="{cls}">{arr} {sign}{pct:.1f}% {t("ref_compared_prev_period", lang)}</span>'
                else:
                    orders_footer = f'<span class="kpi-delta-neutral">{t("ref_units_sold_count", lang, count=total_units)}</span>'

                kpi_grid_html = textwrap.dedent(f"""
                <div class="kpi-grid">
                    <div class="kpi-card">
                        <div class="kpi-header">
                            <span class="kpi-title">{t('ref_revenue_title', lang)}</span>
                            <span class="kpi-icon-wrap" style="background:#EAF6F1; color:#047857;">
                                {get_svg_icon('bar_chart', size=16, color='#047857')}
                            </span>
                        </div>
                        <div class="kpi-value">{card_rev_val}</div>
                        <div class="kpi-footer">{revenue_footer}</div>
                    </div>

                    <div class="kpi-card">
                        <div class="kpi-header">
                            <span class="kpi-title">{t('ref_profit_title', lang)}</span>
                            <span class="kpi-icon-wrap" style="background:#EAF6F1; color:#047857;">
                                {get_svg_icon('coins', size=16, color='#047857')}
                            </span>
                        </div>
                        <div class="kpi-value">{card_profit_val}</div>
                        <div class="kpi-footer">{profit_footer}</div>
                    </div>

                    <div class="kpi-card">
                        <div class="kpi-header">
                            <span class="kpi-title">{t('ref_margin_title', lang)}</span>
                            <span class="kpi-icon-wrap" style="background:#EAF6F1; color:#047857;">
                                {get_svg_icon('percent', size=16, color='#047857')}
                            </span>
                        </div>
                        <div class="kpi-value">{card_margin_val}</div>
                        <div class="kpi-footer">{margin_footer}</div>
                    </div>

                    <div class="kpi-card">
                        <div class="kpi-header">
                            <span class="kpi-title">{t('ref_orders_title', lang)}</span>
                            <span class="kpi-icon-wrap" style="background:#EAF6F1; color:#047857;">
                                {get_svg_icon('shopping_cart', size=16, color='#047857')}
                            </span>
                        </div>
                        <div class="kpi-value">{card_orders_val}</div>
                        <div class="kpi-footer">{orders_footer}</div>
                    </div>
                </div>
                """).strip()
                render_trusted_html(kpi_grid_html)

                # 2. Primary Reference Charts Row: Sales by Month & Top Products by Revenue
                ref_c1, ref_c2 = st.columns(2)
                with ref_c1:
                    month_rows_html = []
                    if "date" in df.columns:
                        _m_df = df.copy()
                        _m_df["_m"] = pd.to_datetime(_m_df["date"], errors="coerce").dt.to_period("M").astype(str)
                        _m_agg = _m_df.groupby("_m")["line_revenue"].sum().reset_index().sort_values("_m")
                        _m_max = max(float(_m_agg["line_revenue"].max()), 1.0) if len(_m_agg) > 0 else 1.0
                        for _, mr in _m_agg.iterrows():
                            pct_w = max(4.0, min(100.0, float(mr["line_revenue"]) / _m_max * 100.0))
                            month_rows_html.append(
                                f'<div class="ref-bar-row"><div class="ref-bar-head">'
                                f'<span class="ref-bar-label">{mr["_m"]}</span>'
                                f'<span class="ref-bar-val">{format_currency_amount(mr["line_revenue"], _ov_curr)}</span></div>'
                                f'<div class="ref-bar-track"><div class="ref-bar-fill" style="width:{pct_w:.1f}%;"></div></div></div>'
                            )
                    render_trusted_html(
                        f'<div class="ref-panel-card"><div class="ref-panel-title">{t("ref_sales_by_month", lang)}</div>'
                        f'{"".join(month_rows_html) if month_rows_html else t("err_zero_rows", lang)}</div>'
                    )

                with ref_c2:
                    top_rows_html = []
                    top_prod_name = "-"
                    top_prod_rev = 0.0
                    if "product" in df.columns:
                        _p_agg = df.groupby("product")["line_revenue"].sum().reset_index().sort_values("line_revenue", ascending=False).head(5)
                        _p_max = max(float(_p_agg["line_revenue"].max()), 1.0) if len(_p_agg) > 0 else 1.0
                        if len(_p_agg) > 0:
                            top_prod_name = str(_p_agg.iloc[0]["product"])
                            top_prod_rev = float(_p_agg.iloc[0]["line_revenue"])
                        for _, pr in _p_agg.iterrows():
                            pct_w = max(4.0, min(100.0, float(pr["line_revenue"]) / _p_max * 100.0))
                            top_rows_html.append(
                                f'<div class="ref-bar-row"><div class="ref-bar-head">'
                                f'<span class="ref-bar-label">{pr["product"]}</span>'
                                f'<span class="ref-bar-val">{format_currency_amount(pr["line_revenue"], _ov_curr)}</span></div>'
                                f'<div class="ref-bar-track"><div class="ref-bar-fill" style="width:{pct_w:.1f}%;"></div></div></div>'
                            )
                    render_trusted_html(
                        f'<div class="ref-panel-card"><div class="ref-panel-title">{t("ref_top_products_rev", lang)}</div>'
                        f'{"".join(top_rows_html) if top_rows_html else t("err_zero_rows", lang)}</div>'
                    )

                # 3. Bottom Summary + Grounded Insight + Ask AI Analyst CTA
                bot_c1, bot_c2 = st.columns(2)
                with bot_c1:
                    render_trusted_html(f"""
                    <div class="ref-panel-card">
                        <div class="ref-panel-title">{t('ref_extra_summary', lang)}</div>
                        <div class="ref-summary-row">
                            <span style="color:#52665F; font-weight:600;">{t('ref_net_units', lang)}</span>
                            <span style="color:#142C25; font-weight:800; direction:ltr;">{total_units:,}</span>
                        </div>
                        <div class="ref-summary-row">
                            <span style="color:#52665F; font-weight:600;">{t('ref_aov_label', lang)}</span>
                            <span style="color:#142C25; font-weight:800; direction:ltr;">{format_currency_amount(aov_val, _ov_curr)}</span>
                        </div>
                    </div>
                    """)
                with bot_c2:
                    render_trusted_html(f"""
                    <div class="ref-panel-card">
                        <div class="ref-panel-title">{get_svg_icon('sparkles', size=18, color='#047857')}<span>{t('ref_data_insight', lang)}</span></div>
                        <div style="font-size:0.98rem; font-weight:700; color:#142C25; margin-bottom:6px; direction:ltr; unicode-bidi:isolate;">
                            {top_prod_name} — {format_currency_amount(top_prod_rev, _ov_curr)}
                        </div>
                        <div style="font-size:0.86rem; color:#52665F; margin-bottom:8px;">
                            {t('ref_top_product_insight', lang)}
                        </div>
                    </div>
                    """)
                    def _go_to_agent_view():
                        st.session_state.current_view_key = "agent"
                        st.session_state[f"nav_radio_widget_{st.session_state.language}"] = "agent"

                    st.button(
                        f"✨ {t('btn_ask_ai_analyst', lang)}",
                        type="primary",
                        use_container_width=True,
                        key="btn_overview_ask_agent",
                        on_click=_go_to_agent_view,
                    )

                # 4. Detailed Analytics Charts Row (Category & Revenue Trend)
                import altair as alt
                chart_col1, chart_col2 = st.columns(2)

                with chart_col1:
                    with st.container(border=True):
                        render_trusted_html(f"""
                        <div class="analytics-card-header">
                            <span class="analytics-card-title">{t('chart_category_perf', lang)}</span>
                            <span class="analytics-legend">
                                <span style="display:inline-block;width:8px;height:8px;border-radius:50%;background:#d97706;"></span>
                                <span>{t('ref_col_sales_revenue', lang)}</span>
                            </span>
                        </div>
                        """)
                        if "category" in df.columns:
                            cat_df = df.groupby("category")["line_revenue"].sum().reset_index()
                            cat_df = cat_df.sort_values("line_revenue", ascending=False)
                            if lang == "ar":
                                cat_df["category_label"] = cat_df["category"].map(lambda c: CATEGORY_MAP_AR.get(c, c))
                            else:
                                cat_df["category_label"] = cat_df["category"]
                            _alt_fmt0 = "$,.0f" if _ov_curr == "USD" else ",.0f"
                            _alt_fmt2 = "$,.2f" if _ov_curr == "USD" else ",.2f"
                            _rev_tip_title = t("axis_revenue", lang) if _ov_curr == "USD" else f"{t('axis_revenue', lang).replace(' ($)', '')} ({_ov_curr})"
                            bars = (
                                alt.Chart(cat_df)
                                .mark_bar(color="#047857", cornerRadiusEnd=4)
                                .encode(
                                    x=alt.X("category_label:N", title=None, sort="-y", axis=alt.Axis(labelAngle=0, labelColor="#475569", labelFontSize=11)),
                                    y=alt.Y("line_revenue:Q", title=None, axis=alt.Axis(format=_alt_fmt0, labelColor="#64748b", gridColor="#f1f5f9")),
                                    tooltip=[
                                        alt.Tooltip("category_label:N", title=t("axis_category", lang)),
                                        alt.Tooltip("line_revenue:Q", title=_rev_tip_title, format=_alt_fmt2),
                                    ],
                                )
                            )
                            text = bars.mark_text(
                                align="center",
                                baseline="bottom",
                                dy=-6,
                                color="#475569",
                                fontSize=11,
                                fontWeight=600,
                            ).encode(
                                text=alt.Text("line_revenue:Q", format=_alt_fmt0)
                            )
                            cat_chart = (bars + text).properties(height=240)
                            st.altair_chart(cat_chart, use_container_width=True)
                        else:
                            st.info(t("info_no_category", lang))

                with chart_col2:
                    with st.container(border=True):
                        render_trusted_html(f"""
                        <div class="analytics-card-header">
                            <span class="analytics-card-title">{t('chart_revenue_trend', lang)}</span>
                            <span class="analytics-legend">
                                <span style="display:inline-block;width:8px;height:8px;border-radius:50%;background:#059669;"></span>
                                <span>{t('kpi_net_revenue', lang)}</span>
                            </span>
                        </div>
                        """)
                        if "date" in df.columns:
                            date_df = df.groupby("date")["line_revenue"].sum().reset_index().sort_values("date")
                            trend_chart = (
                                alt.Chart(date_df)
                                .mark_area(
                                    line={"color": "#059669", "strokeWidth": 2.5},
                                    color=alt.Gradient(
                                        gradient="linear",
                                        stops=[
                                            alt.GradientStop(color="rgba(5, 150, 105, 0.25)", offset=0),
                                            alt.GradientStop(color="rgba(5, 150, 105, 0.01)", offset=1),
                                        ],
                                        x1=1, x2=1, y1=1, y2=0,
                                    ),
                                    point={"color": "#047857", "size": 36, "filled": True},
                                    interpolate="monotone",
                                )
                                .encode(
                                    x=alt.X("date:T", title=None, axis=alt.Axis(format="%d %b", labelAngle=0, labelColor="#475569", labelFontSize=11, gridColor="#f1f5f9")),
                                    y=alt.Y("line_revenue:Q", title=None, axis=alt.Axis(format="$,.0f" if _ov_curr == "USD" else ",.0f", labelColor="#64748b", gridColor="#f1f5f9")),
                                    tooltip=[
                                        alt.Tooltip("date:T", title=t("axis_date", lang), format="%Y-%m-%d"),
                                        alt.Tooltip(
                                            "line_revenue:Q",
                                            title=t("axis_revenue", lang) if _ov_curr == "USD" else f"{t('axis_revenue', lang).replace(' ($)', '')} ({_ov_curr})",
                                            format="$,.2f" if _ov_curr == "USD" else ",.2f",
                                        ),
                                    ],
                                )
                                .properties(height=240)
                            )
                            st.altair_chart(trend_chart, use_container_width=True)

                # 3. Top Products Summary Table (Ref. Image 3 Bottom Card)
                if "product" in df.columns:
                    agg_dict = {"line_revenue": "sum", "quantity": "sum"}
                    group_cols = ["product"]
                    if "category" in df.columns:
                        group_cols.append("category")
                    prod_summary = df.groupby(group_cols).agg(agg_dict).reset_index()
                    prod_summary = prod_summary.sort_values("line_revenue", ascending=False).head(5)
                    prod_summary["#"] = list(range(1, len(prod_summary) + 1))

                    table_rows = []
                    for _, row in prod_summary.iterrows():
                        raw_cat = row.get("category", "-")
                        cat_display = CATEGORY_MAP_AR.get(raw_cat, raw_cat) if lang == "ar" else raw_cat
                        table_rows.append(f"""
                        <tr>
                            <td style="width: 45px; color: #64748b; font-weight: 600;">{row['#']}</td>
                            <td style="font-weight: 600; color: #0f172a;">
                                <span style="display: inline-flex; align-items: center; gap: 8px;">
                                    <span style="display: inline-flex; align-items: center; justify-content: center; width: 28px; height: 28px; border-radius: 6px; background: #f1f5f9; color: #64748b;">
                                        {get_svg_icon('package', size=15, color='#64748b')}
                                    </span>
                                    <span>{row['product']}</span>
                                </span>
                            </td>
                            <td style="color: #475569;">{cat_display}</td>
                            <td style="font-weight: 600; color: #0f172a;">{int(row['quantity']):,}</td>
                            <td style="font-weight: 700; color: #047857; direction: ltr; text-align: left;">{format_currency_amount(row['line_revenue'], _ov_curr)}</td>
                        </tr>
                        """)

                    render_trusted_html(f"""
                    <div class="top-products-card">
                        <div style="font-size: 1.15rem; font-weight: 700; color: #0f172a; margin-bottom: 4px;">
                            {t('ref_top_products_card_title', lang)}
                        </div>
                        <div class="ref-table-wrap">
                            <table class="ref-table">
                                <thead>
                                    <tr>
                                        <th style="width: 45px;">#</th>
                                        <th>{t('ref_col_product_name', lang)}</th>
                                        <th>{t('ref_col_category_name', lang)}</th>
                                        <th>{t('ref_col_sales_volume', lang)}</th>
                                        <th>{t('ref_col_sales_revenue', lang)}</th>
                                    </tr>
                                </thead>
                                <tbody>
                                    {''.join(table_rows)}
                                </tbody>
                            </table>
                        </div>
                    </div>
                    """)

                # 4. Detailed Visualizations Expander (Top Products Horizontal Bar & Regional Distribution)
                with st.expander(f"📊 {t('chart_top_products', lang)} & {t('chart_revenue_by_region', lang)}", expanded=False):
                    exp_c1, exp_c2 = st.columns(2)
                    with exp_c1:
                        st.subheader(t("chart_top_products", lang))
                        if "product" in df.columns:
                            prod_df = df.groupby("product")["line_revenue"].sum().reset_index()
                            prod_df = prod_df.sort_values("line_revenue", ascending=False).head(5)
                            top_prod_chart = (
                                alt.Chart(prod_df)
                                .mark_bar(color="#059669", cornerRadiusEnd=3)
                                .encode(
                                    x=alt.X("line_revenue:Q", title=t("axis_revenue", lang)),
                                    y=alt.Y(
                                        "product:N",
                                        title=t("axis_product", lang),
                                        sort=alt.EncodingSortField(field="line_revenue", order="descending"),
                                        axis=alt.Axis(labelLimit=350),
                                    ),
                                    tooltip=[
                                        alt.Tooltip("product:N", title=t("axis_product", lang)),
                                        alt.Tooltip(
                                            "line_revenue:Q",
                                            title=t("axis_revenue", lang) if _ov_curr == "USD" else f"{t('axis_revenue', lang).replace(' ($)', '')} ({_ov_curr})",
                                            format="$,.2f" if _ov_curr == "USD" else ",.2f",
                                        ),
                                    ],
                                )
                                .properties(height=280)
                            )
                            st.altair_chart(top_prod_chart, use_container_width=True)

                    with exp_c2:
                        st.subheader(t("chart_revenue_by_region", lang))
                        if "region" in df.columns:
                            reg_df = df.groupby("region")["line_revenue"].sum().reset_index()
                            reg_df = reg_df.sort_values("line_revenue", ascending=False)
                            reg_chart = (
                                alt.Chart(reg_df)
                                .mark_bar(color="#059669", cornerRadiusEnd=3)
                                .encode(
                                    x=alt.X("region:N", title=t("axis_region", lang), sort="-y"),
                                    y=alt.Y("line_revenue:Q", title=t("axis_revenue", lang)),
                                    tooltip=[
                                        alt.Tooltip("region:N", title=t("axis_region", lang)),
                                        alt.Tooltip(
                                            "line_revenue:Q",
                                            title=t("axis_revenue", lang) if _ov_curr == "USD" else f"{t('axis_revenue', lang).replace(' ($)', '')} ({_ov_curr})",
                                            format="$,.2f" if _ov_curr == "USD" else ",.2f",
                                        ),
                                    ],
                                )
                                .properties(height=280)
                            )
                            st.altair_chart(reg_chart, use_container_width=True)
                        else:
                            st.info(t("info_no_region", lang))


# -----------------------------------------------------------------------------
# View 2: 💬 AI Sales Agent (Gemini + MCP)
# -----------------------------------------------------------------------------
elif active_view == "agent":
    render_trusted_html('<span class="rm-agent-view-anchor"></span>')

    # Format active period for slim context bar
    active_period_str = t("ref_context_period", lang)
    if st.session_state.dataset_loaded:
        try:
            _active_ds = DatasetManager.get_dataset(st.session_state.session_id)
            if len(_active_ds.valid_df) > 0:
                active_period_str = format_dataset_date_span(_active_ds.valid_df, lang)
        except Exception:
            pass

    sample_csv_path = WORKSPACE_ROOT / "sample_data" / "synthetic_sales.csv"
    has_chat = bool(st.session_state.chat_history)

    # Slim Top Action Bar: shown when chat is active or dataset is loaded (eliminates duplicate alerts)
    if has_chat or st.session_state.dataset_loaded:
        _ds_source_badge = t("ds_badge_none", lang)
        if st.session_state.dataset_loaded:
            try:
                _ads_ctx = DatasetManager.get_dataset(st.session_state.session_id)
                _ds_source_badge = t("ds_badge_demo", lang) if _ads_ctx.is_synthetic else t("ds_badge_store", lang)
            except Exception:
                _ds_source_badge = t("ds_badge_store", lang)
        _scope_msg = (
            f"{_ds_source_badge} · {t('agent_scope_full_dataset', lang, span=active_period_str)}"
            if st.session_state.dataset_loaded
            else t("ds_badge_none", lang)
        )
        _strip_html = f"""
            <div class="agent-context-strip">
                <span style="display:inline-flex; align-items:center; gap:7px; color:#142C25; font-weight:600;">
                    {get_svg_icon('calendar', size=15, color='#047857')}
                    <span>{_scope_msg}</span>
                </span>
                <span style="display:inline-flex; align-items:center; gap:6px; color:#52665F; font-weight:600;">
                    {get_svg_icon('shield_check', size=15, color='#047857')}
                    <span>{t('agent_approval_pill', lang)}</span>
                </span>
            </div>
        """
        if has_chat:
            nc_col1, nc_col2 = st.columns([7.5, 2.5])
            with nc_col1:
                render_trusted_html(_strip_html)
            with nc_col2:
                if st.button(f"+ {t('btn_new_chat', lang)}", use_container_width=True, key="btn_new_chat_main"):
                    st.session_state.chat_history = []
                    st.session_state.pending_approval = None
                    st.session_state.last_generated_report = None
                    st.session_state.staged_prompt = None
                    st.rerun()
        else:
            render_trusted_html(_strip_html)

    # Centered Welcome State: visible ONLY before conversation starts
    if not has_chat:
        _welcome_logo_b64 = _load_ui_asset_b64("logo-mark.png")
        _welcome_logo_html = (
            f'<img src="data:image/png;base64,{_welcome_logo_b64}" alt="RetailMind AI" '
            'style="width: 48px; height: 48px; object-fit: contain;" />'
            if _welcome_logo_b64
            else get_svg_icon("brand_leaf", size=30, color="#047857")
        )
        _w_title = t("agent_welcome_box_title", lang) if st.session_state.dataset_loaded else t("agent_welcome_no_data_title", lang)
        _w_sub = t("agent_welcome_box_sub", lang) if st.session_state.dataset_loaded else t("agent_welcome_no_data_sub", lang)

        render_trusted_html(
            f"""
            <div class="agent-welcome-hero" style="margin: 0.25rem auto 0.85rem auto; text-align: center;">
                <div class="agent-welcome-logo-box">{_welcome_logo_html}</div>
                <h2 style="margin: 0 0 6px 0; font-size: 1.42rem; font-weight: 800; color: #142C25; letter-spacing: -0.02em; text-align: center;">{_w_title}</h2>
                <p style="margin: 0 auto; max-width: 520px; font-size: 0.88rem; color: #52665F; line-height: 1.55; text-align: center;">{_w_sub}</p>
            </div>
            """
        )

        # Centered container for dual CTAs and compact 2x2 suggestion cards
        _, _w_center, _ = st.columns([1.1, 6.8, 1.1])
        with _w_center:
            if not st.session_state.dataset_loaded:
                _cta_c1, _cta_c2 = st.columns(2)
                with _cta_c1:
                    st.button(
                        t("agent_btn_upload_csv", lang),
                        type="primary",
                        use_container_width=True,
                        key="btn_agent_upload_csv",
                        on_click=_navigate_to_view,
                        args=("dataset",),
                    )
                with _cta_c2:
                    if sample_csv_path.exists():
                        if st.button(t("agent_btn_try_sample", lang), use_container_width=True, key="btn_agent_empty_load"):
                            with st.spinner(t("spinner_load_sample", lang)):
                                load_dataset_from_path(sample_csv_path, "synthetic_sales.csv")
                                st.rerun()
                st.markdown("<div style='height: 10px;'></div>", unsafe_allow_html=True)

            # Analytical suggestion cards: shown ONLY after an active dataset is explicitly selected
            if st.session_state.dataset_loaded:
                def _clean_sug_title(raw: str) -> str:
                    for em in ("📈 ", "📦 ", "⚠️ ", "📊 "):
                        raw = raw.replace(em, "")
                    return raw.strip()

                _sug_items = [
                    ("rm-sug-rev", _clean_sug_title(t("ref_pill_revenue_summary", lang)), t("agent_sug_1_sub", lang), t("query_revenue", lang), "pill_rev"),
                    ("rm-sug-prod", _clean_sug_title(t("ref_pill_top_products", lang)), t("agent_sug_2_sub", lang), t("query_top_prods", lang), "pill_prods"),
                    ("rm-sug-anom", _clean_sug_title(t("ref_pill_anomalies", lang)), t("agent_sug_3_sub", lang), t("query_compare", lang), "pill_anom"),
                    ("rm-sug-rep", _clean_sug_title(t("ref_pill_profit_report", lang)), t("agent_sug_4_sub", lang), t("query_report", lang), "pill_rep"),
                ]
                for _row_idx in range(0, 4, 2):
                    _sc1, _sc2 = st.columns(2)
                    for _col, _item in zip((_sc1, _sc2), _sug_items[_row_idx:_row_idx + 2]):
                        _marker_cls, _s_title, _s_sub, _s_query, _s_key = _item
                        with _col:
                            render_trusted_html(f'<span class="rm-sug-marker {_marker_cls}"></span>')
                            if st.button(f"**{_s_title}**  \n{_s_sub}", use_container_width=True, key=_s_key):
                                st.session_state.staged_prompt = _s_query
                                st.rerun()

    # Brand-aligned chat avatars (no red/orange defaults)
    _user_avatar_p = WORKSPACE_ROOT / "src" / "retailmind" / "ui" / "assets" / "avatar_user.svg"
    _asst_avatar_p = WORKSPACE_ROOT / "src" / "retailmind" / "ui" / "assets" / "avatar_assistant.svg"
    _user_avatar = str(_user_avatar_p) if _user_avatar_p.is_file() else "user"
    _asst_avatar = str(_asst_avatar_p) if _asst_avatar_p.is_file() else "assistant"

    # Render chat messages (dedicated space once conversation begins)
    for msg in st.session_state.chat_history:
        _msg_role = msg["role"]
        _msg_avatar = _user_avatar if _msg_role == "user" else _asst_avatar
        with st.chat_message(_msg_role, avatar=_msg_avatar):
            render_trusted_html(f'<span class="rm-role-{"user" if _msg_role == "user" else "assistant"}"></span>')
            st.markdown(msg["content"])
            if "transparency" in msg and msg["transparency"]:
                t_data = msg["transparency"]
                stepper_html = render_dynamic_execution_stepper(t_data, lang)
                if stepper_html:
                    render_trusted_html(stepper_html)

                # 1. User-Facing Business Steps (Free of MCP, stdio, tokens, costs, or code names)
                tool_history = t_data.get("tool_calls_history", [])
                if tool_history:
                    user_header = t("user_steps_header", lang, count=len(tool_history))
                    with st.expander(f"📋 {user_header}", expanded=False):
                        steps_html = render_user_execution_steps_html(t_data, lang)
                        render_trusted_html(steps_html)

                # 2. Advanced Technical Diagnostics (Accessible to AUTHORIZED DEVELOPERS ONLY)
                if check_developer_authorization():
                    dev_header = t("dev_diagnostics_header", lang)
                    with st.expander(f"🛠️ {dev_header}", expanded=False):
                        st.markdown(t("lbl_transport", lang, transport=t_data.get("execution_transport", "mcp")))
                        st.markdown(t("lbl_stop_reason", lang, reason=t_data.get("stop_reason")))
                        st.markdown(
                            t(
                                "lbl_tokens_cost",
                                lang,
                                tokens=t_data.get("total_tokens"),
                                cost=t_data.get("total_cost_usd", 0.0),
                            )
                        )
                        st.progress(min(1.0, t_data.get("total_cost_usd", 0.0) / settings.budget_per_task_usd))
                        pct = min(100.0, (t_data.get("total_cost_usd", 0.0) / settings.budget_per_task_usd) * 100)
                        st.caption(t("caption_budget_pct", lang, pct=pct, cap=settings.budget_per_task_usd))

                        if tool_history:
                            st.markdown(t("tool_audit_title", lang))
                            for tc in tool_history:
                                st.markdown(
                                    t(
                                        "tool_audit_line",
                                        lang,
                                        turn=tc.get("turn"),
                                        tool=tc.get("tool"),
                                        transport=tc.get("transport"),
                                        status=tc.get("status"),
                                    )
                                )

    # Pending Approval Card (Human-in-the-Loop)
    if st.session_state.pending_approval:
        pending = st.session_state.pending_approval
        render_trusted_html(
            f"""
            <div class="approval-card">
                <div style="display: flex; align-items: center; justify-content: space-between; margin-bottom: 12px; flex-wrap: wrap; gap: 8px;">
                    <div style="display: flex; align-items: center; gap: 10px;">
                        <div style="background: #ecfdf5; border: 1px solid #a7f3d0; padding: 8px; border-radius: 10px; color: #059669;">
                            {get_svg_icon('file_spreadsheet', size=22, color='#059669')}
                        </div>
                        <div>
                            <div style="font-weight: 700; font-size: 1.05rem; color: #0f172a;">{t('ref_approval_card_title', lang)}</div>
                            <div style="font-size: 0.80rem; color: #64748b;">{t('ref_approval_card_sub', lang, title=pending.get("title", "Sales Report"))}</div>
                        </div>
                    </div>
                    <div class="status-badge badge-warning">
                        {get_svg_icon('clock', size=13, color='#d97706')}
                        <span>{t('ref_pending_review', lang)}</span>
                    </div>
                </div>
            </div>
            """
        )

        col_app, col_deny = st.columns([1, 1])
        if col_app.button(t("btn_approve_report", lang), use_container_width=True, key="btn_app_rep"):
            _expected_fp = pending.get("dataset_fingerprint")
            _current_fp = st.session_state.get("dataset_fingerprint", "")
            if _expected_fp and _current_fp and _expected_fp != _current_fp:
                st.session_state.pending_approval = None
                st.error(t("msg_report_failed", lang, error="Active dataset changed after preview; please regenerate preview."))
                st.rerun()
            with st.spinner(t("spinner_authorizing_report", lang)):
                auth_service = AuthorizationService.get_default_service()
                ticket = auth_service.issue_ticket(
                    user_id=st.session_state.user_id,
                    session_id=st.session_state.session_id,
                    tool_name="generate_report",
                    params=pending["args"],
                    dataset_fingerprint=st.session_state.get("dataset_fingerprint", ""),
                )

                async def execute_approved_report():
                    client = RetailMindMCPClient(caller_user_id=st.session_state.user_id)
                    async with client:
                        call_args = dict(pending["args"], auth_ticket=ticket)
                        return await client.call_tool("generate_report", call_args)

                result = asyncio.run(execute_approved_report())
                st.session_state.pending_approval = None

                if result.get("status") == "success":
                    st.success(
                        t(
                            "msg_report_success",
                            lang,
                            path=result.get("file_path"),
                            size=result.get("file_size_bytes"),
                        )
                    )
                    st.session_state.last_generated_report = result.get("file_path")
                    _rep_ds = DatasetManager.get_dataset(st.session_state.session_id) if st.session_state.dataset_loaded else None
                    _rep_source = t("ds_badge_demo", lang) if (_rep_ds and _rep_ds.is_synthetic) else t("ds_badge_store", lang)
                    _rep_span = format_dataset_date_span(_rep_ds.valid_df, lang) if (_rep_ds and len(_rep_ds.valid_df) > 0) else "-"
                    st.session_state.session_reports.append({
                        "title": pending.get("title", t("reports_default_title", lang)),
                        "format": pending.get("args", {}).get("format", "markdown"),
                        "file_path": result.get("file_path"),
                        "content_sha256": result.get("content_sha256"),
                        "data_source": _rep_source,
                        "period": _rep_span,
                        "created_at": format_current_date(lang),
                    })
                    st.session_state.chat_history.append({
                        "role": "assistant",
                        "content": t("chat_report_approved_content", lang, path=result.get("file_path")),
                    })
                else:
                    st.error(t("msg_report_failed", lang, error=result.get("message")))
                st.rerun()

        if col_deny.button(t("btn_deny_report", lang), use_container_width=True, key="btn_deny_rep"):
            st.session_state.pending_approval = None
            AuditLogger.get_default_logger().log_event(
                task_id=f"denial_{uuid.uuid4().hex[:6]}",
                user_id=st.session_state.user_id,
                session_id=st.session_state.session_id,
                tool_name="generate_report",
                action_type="WRITE",
                decision="DENIED",
                authorization_outcome="REJECTED_BY_USER_UI",
                execution_status="BLOCKED",
                reason_code="UI_USER_DENIED_APPROVAL",
                transport="mcp",
            )
            st.session_state.chat_history.append({
                "role": "assistant",
                "content": t("chat_report_denied_content", lang),
            })
            st.rerun()

    # Download Button for last generated report
    if st.session_state.last_generated_report:
        report_p = Path(st.session_state.last_generated_report)
        if not report_p.is_absolute():
            report_p = settings.workspace_root / report_p
        try:
            resolved_report = report_p.resolve()
            resolved_reports_dir = settings.reports_dir.resolve()
            if resolved_report.exists() and resolved_report.is_relative_to(resolved_reports_dir):
                mime_type = "text/csv" if resolved_report.suffix.lower() == ".csv" else "text/markdown"
                st.download_button(
                    label=t("btn_download_report", lang, filename=resolved_report.name),
                    data=resolved_report.read_text(encoding="utf-8"),
                    file_name=resolved_report.name,
                    mime=mime_type,
                )
        except Exception:
            pass

    # Staged prompt review bar (gives user full visibility and edit agency)
    staged_val = st.session_state.get("staged_prompt")
    user_input_from_staged = None
    if staged_val:
        st.markdown(
            f"""
            <div style="background: #ecfdf5; border: 1px solid #a7f3d0; border-radius: 10px; padding: 10px 14px; margin: 10px 0; display: flex; align-items: center; justify-content: space-between; flex-wrap: wrap; gap: 8px;">
                <div style="font-size: 0.85rem; color: #065f46;">
                    <span style="font-weight: 700;">{t('ref_staged_query', lang)}</span>
                    <span>"{staged_val}"</span>
                </div>
            </div>
            """,
            unsafe_allow_html=True,
        )
        col_s1, col_s2 = st.columns([3, 1])
        if col_s1.button(f"{t('ref_btn_send_staged', lang)}", use_container_width=True, key="btn_send_staged_exec"):
            user_input_from_staged = staged_val
            st.session_state.staged_prompt = None
        if col_s2.button(f"✕ {t('ref_btn_clear_staged', lang)}", use_container_width=True, key="btn_clear_staged_exec"):
            st.session_state.staged_prompt = None
            st.rerun()

    # Chat Input Box (disabled until an active dataset is selected)
    _chat_ph = t("chat_input_prompt", lang) if st.session_state.dataset_loaded else t("agent_chat_disabled_ph", lang)
    user_input = st.chat_input(_chat_ph, disabled=not st.session_state.dataset_loaded) or user_input_from_staged
    if user_input and not st.session_state.dataset_loaded:
        st.warning(t("agent_need_dataset_guard", lang))
    elif user_input:
        st.session_state.chat_history.append({"role": "user", "content": user_input})
        with st.chat_message("user", avatar=_user_avatar):
            render_trusted_html('<span class="rm-role-user"></span>')
            st.markdown(user_input)

        with st.chat_message("assistant", avatar=_asst_avatar):
            render_trusted_html('<span class="rm-role-assistant"></span>')
            with st.status(t("spinner_agent_thinking", lang), state="running", expanded=False) as _agent_status:
                agent = RetailMindAgent(
                    model_id=settings.gemini_model,
                    execution_transport="mcp",
                )

                def ui_approval_callback(tool_name: str, args: Dict[str, Any]) -> bool:
                    if tool_name == "generate_report":
                        st.session_state.pending_approval = {
                            "title": args.get("title", "Executive Report"),
                            "args": args,
                        }
                        return False
                    return True

                try:
                    result: AgentResult = agent.run_task(
                        user_query=user_input,
                        session_id=st.session_state.session_id,
                        user_id=st.session_state.user_id,
                        csv_path=st.session_state.active_csv_path,
                        approval_callback=ui_approval_callback,
                        language=lang,
                    )
                    _v_stat = getattr(result, "verification_status", "VERIFIED")
                    _status_lbl = (
                        t("verify_status_verified", lang) if _v_stat == "VERIFIED"
                        else t("verify_status_partial", lang) if _v_stat == "PARTIAL"
                        else t("verify_status_blocked", lang) if _v_stat == "BLOCKED"
                        else t("verify_status_failed", lang)
                    )
                    _agent_status.update(
                        label=_status_lbl,
                        state="complete" if _v_stat in ("VERIFIED", "PARTIAL") else "error",
                        expanded=False,
                    )

                    st.markdown(result.final_answer)

                    transparency_data = {
                        "tool_calls_count": result.tool_calls_count,
                        "turns_executed": result.turns_executed,
                        "stop_reason": result.stop_reason,
                        "total_tokens": result.total_tokens,
                        "total_cost_usd": result.total_cost_usd,
                        "execution_transport": result.execution_transport,
                        "tool_calls_history": result.tool_calls_history,
                        "verification_status": _v_stat,
                        "is_verified": getattr(result, "is_verified", _v_stat == "VERIFIED"),
                    }

                    st.session_state.chat_history.append({
                        "role": "assistant",
                        "content": result.final_answer,
                        "transparency": transparency_data,
                    })
                    st.rerun()
                except Exception as exc:
                    friendly_err = t("agent_error_friendly", lang)
                    st.error(friendly_err)
                    if check_developer_authorization():
                        st.exception(exc)
                    st.session_state.chat_history.append({
                        "role": "assistant",
                        "content": f"⚠️ {friendly_err}",
                    })
                    st.rerun()


# -----------------------------------------------------------------------------
# View 3: 📁 Dataset Ingestion & Validation (Data & Governance)
# -----------------------------------------------------------------------------
elif active_view == "dataset":
    from html import escape as _html_escape
    from src.retailmind.data.loader import ColumnMappingRequiredError
    from src.retailmind.tools.implementations import profile_dataset_columns

    dataset = None
    valid_rows_count = 0
    if st.session_state.dataset_loaded:
        try:
            dataset = DatasetManager.get_dataset(st.session_state.session_id)
            valid_rows_count = len(dataset.valid_df)
        except Exception:
            pass

    is_trusted_local_upload = is_trusted_local_session()
    sample_csv_path = WORKSPACE_ROOT / "sample_data" / "synthetic_sales.csv"

    def _try_ingest_bytes(raw_bytes: bytes, fname: str, col_map: Optional[Dict[str, str]] = None) -> bool:
        try:
            load_dataset_from_bytes(raw_bytes, fname, column_mapping=col_map)
            st.session_state.uploader_has_error = False
            st.success(t("msg_csv_success", lang, name=fname))
            return True
        except RowLimitExceededError as exc:
            st.session_state.uploader_has_error = True
            st.error(t("err_row_limit_title", lang))
            st.markdown(t("err_row_limit_desc", lang, name=fname, rows=exc.row_count))
        except ValueError as exc:
            st.session_state.uploader_has_error = True
            err_text = str(exc)
            if isinstance(exc, ColumnMappingRequiredError):
                st.session_state["pending_column_mapping_upload"] = {
                    "bytes": raw_bytes,
                    "filename": fname,
                    "missing": exc.missing_required,
                    "available": exc.available_columns,
                    "auto_mapped": exc.auto_mapped,
                    "collisions": exc.collisions,
                }
                st.warning(t("data_mapping_title", lang))
            elif "UNAUTHENTICATED_DEMO_RESTRICTION" in err_text:
                st.error(t("err_unauthenticated_demo_title", lang))
                st.markdown(t("err_unauthenticated_demo_desc", lang))
            elif "LOCAL_TESTING_REJECTED_PUBLIC_BINDING" in err_text:
                st.error(t("err_local_public_binding_title", lang))
                st.markdown(t("err_local_public_binding_desc", lang))
            elif "missing required columns" in err_text.lower():
                st.error(t("err_csv_missing_columns_title", lang))
                st.markdown(t("err_csv_missing_columns_desc", lang, columns=err_text))
            else:
                st.error(t("err_csv_parse", lang, error=err_text))
        except Exception as exc:
            st.session_state.uploader_has_error = True
            st.error(t("err_csv_parse", lang, error=exc))
        return False

    # Card 1: Sales File Ingestion & Temporary Storage Notice
    render_trusted_html(f"""
    <div class="ref-panel-card" style="padding: 20px;">
        <div class="rm-dropzone-inner" style="border: 1.5px dashed #C8D9CF; border-radius: 16px; background: #FAFDFC; padding: 20px; text-align: center;">
            <div style="width: 44px; height: 44px; border-radius: 12px; background: #EAF6F1; color: #047857; display: inline-flex; align-items: center; justify-content: center; margin-bottom: 10px;">
                {get_svg_icon('cloud_upload', size=22, color='#047857')}
            </div>
            <div style="font-size: 1.08rem; font-weight: 800; color: #142C25;">{t('data_add_file_title', lang)}</div>
            <div style="font-size: 0.85rem; color: #52665F; margin-top: 4px;">{t('data_limits_line', lang)}</div>
        </div>
    </div>
    """)

    act_c1, act_c2 = st.columns(2)
    with act_c1:
        if sample_csv_path.exists():
            if st.button(t("data_btn_load_sample", lang), type="primary", use_container_width=True, key="btn_data_load_sample"):
                with st.spinner(t("spinner_load_sample", lang)):
                    load_dataset_from_path(sample_csv_path, "synthetic_sales.csv")
                    st.rerun()
    with act_c2:
        if sample_csv_path.exists():
            st.download_button(
                label=t("data_btn_download_sample", lang),
                data=sample_csv_path.read_text(encoding="utf-8"),
                file_name="synthetic_sales.csv",
                mime="text/csv",
                use_container_width=True,
                key="btn_data_download_sample",
            )

    _privacy_note = t("data_privacy_local_note", lang) if is_trusted_local_upload else t("data_privacy_demo_note", lang)
    _privacy_bg = "#EAF6F1" if is_trusted_local_upload else "#FFFBEB"
    _privacy_bd = "#C8D9CF" if is_trusted_local_upload else "#FDE68A"
    _privacy_fg = "#064E3B" if is_trusted_local_upload else "#92400E"
    render_trusted_html(
        f"""
        <div style="background: {_privacy_bg}; border: 1px solid {_privacy_bd}; border-radius: 12px; padding: 11px 15px; margin: 10px 0 8px 0; color: {_privacy_fg}; font-size: 0.83rem; font-weight: 600;">
            {_privacy_note}
        </div>
        <div class="rm-temp-notice" style="background: #F8FAFC; border: 1px solid #E2E8E4; border-radius: 10px; padding: 9px 14px; margin-bottom: 12px; color: #52665F; font-size: 0.81rem; display: flex; align-items: center; gap: 8px;">
            {get_svg_icon('info', size=15, color='#047857')}
            <span>{t('data_temp_storage_notice', lang)}</span>
        </div>
        """
    )

    # File Uploader (with confirmation when replacing an existing active dataset)
    _uploader_key = f"v3_file_uploader_{st.session_state.get('uploader_key_nonce', 0)}"
    uploaded_file = st.file_uploader(
        t("uploader_label", lang),
        type=["csv"],
        help=t("data_limits_line", lang),
        key=_uploader_key,
    )
    if uploaded_file is not None:
        _upload_sig = f"{uploaded_file.name}:{uploaded_file.size}"
        if st.session_state.get("last_processed_upload_sig") != _upload_sig:
            st.session_state.last_processed_upload_sig = _upload_sig
            if uploaded_file.size > 10 * 1024 * 1024:
                st.error(t("err_file_size", lang))
            else:
                bytes_data = uploaded_file.getvalue()
                if st.session_state.dataset_loaded and dataset is not None:
                    # Require explicit confirmation before replacing active dataset
                    st.session_state["pending_replace_upload"] = {
                        "bytes": bytes_data,
                        "filename": uploaded_file.name,
                    }
                else:
                    with st.spinner(t("spinner_validating_csv", lang)):
                        if _try_ingest_bytes(bytes_data, uploaded_file.name):
                            st.rerun()

    # Replace Confirmation Dialog (preserves previous dataset on cancel or failure)
    _pending_rep = st.session_state.get("pending_replace_upload")
    if isinstance(_pending_rep, dict) and _pending_rep.get("bytes") is not None:
        st.warning(
            f"**{t('data_replace_confirm_title', lang)}**\n\n"
            + t(
                "data_replace_confirm_desc",
                lang,
                current=st.session_state.get("active_filename", "-"),
                new=_pending_rep.get("filename", "new.csv"),
            )
        )
        _rc1, _rc2 = st.columns(2)
        with _rc1:
            if st.button(t("data_replace_confirm_btn", lang), type="primary", use_container_width=True, key="btn_confirm_replace_csv"):
                _rep_bytes = _pending_rep["bytes"]
                _rep_name = _pending_rep["filename"]
                st.session_state["pending_replace_upload"] = None
                with st.spinner(t("spinner_validating_csv", lang)):
                    if _try_ingest_bytes(_rep_bytes, _rep_name):
                        st.rerun()
        with _rc2:
            if st.button(t("data_replace_cancel_btn", lang), use_container_width=True, key="btn_cancel_replace_csv"):
                st.session_state["pending_replace_upload"] = None
                st.session_state["uploader_key_nonce"] = int(st.session_state.get("uploader_key_nonce", 0)) + 1
                st.session_state["last_processed_upload_sig"] = None
                st.rerun()

    # Inline Manual Column Mapping & Confirmation
    _pending_map = st.session_state.get("pending_column_mapping_upload")
    if isinstance(_pending_map, dict) and _pending_map.get("available"):
        st.markdown(f"#### {t('data_mapping_title', lang)}")
        st.info(t("data_mapping_desc", lang))
        if _pending_map.get("collisions"):
            st.warning(" · ".join(_pending_map["collisions"]))
        _avail_cols = list(_pending_map["available"])
        _auto_inv = {v: k for k, v in (_pending_map.get("auto_mapped") or {}).items()}
        _none_opt = "— Select / اختر —"
        _sel_mapping: Dict[str, str] = {}
        _m_cols = st.columns(2)
        for idx_r, _role in enumerate(["date", "product", "quantity", "unit_price", "unit_cost"]):
            with _m_cols[idx_r % 2]:
                _default_raw = _auto_inv.get(_role)
                _opts = [_none_opt] + _avail_cols
                _def_idx = _opts.index(_default_raw) if _default_raw in _opts else 0
                _chosen = st.selectbox(
                    f"{_role}" + (" *" if _role != "unit_cost" else " (optional)"),
                    options=_opts,
                    index=_def_idx,
                    key=f"col_map_select_{_role}",
                )
                if _chosen != _none_opt:
                    _sel_mapping[_chosen] = _role
        if st.button(t("data_mapping_confirm_btn", lang), type="primary", key="btn_confirm_col_mapping"):
            if _try_ingest_bytes(_pending_map["bytes"], _pending_map["filename"], column_mapping=_sel_mapping):
                st.rerun()

    # Active File Information, Remove File Action & Safe CSV Downloads
    if dataset:
        _src_text = t("ds_badge_demo", lang) if dataset.is_synthetic else t("ds_badge_store", lang)
        _dup_cnt = int(getattr(dataset, "duplicate_rows_count", 0))
        _q_df = build_quarantined_preview_df(dataset, lang)
        _drop_cnt = len(_q_df)
        _cost_txt = t("data_available", lang) if dataset.has_cost_data else t("data_unavailable", lang)
        _req_cols = ["date", "product", "quantity", "unit_price"]
        _missing_cols = [c for c in _req_cols if c not in dataset.valid_df.columns]
        _cols_txt = t("data_all_req_present", lang) if not _missing_cols else ", ".join(_missing_cols)
        _rows_lbl = t("data_rows_unit", lang, count=f"{valid_rows_count:,}")
        _date_span_txt = format_dataset_date_span(dataset.valid_df, lang) if valid_rows_count > 0 else "-"
        _cols_count = len(dataset.valid_df.columns)

        d_col1, d_col2 = st.columns(2)
        with d_col1:
            render_trusted_html(f"""
            <div class="ref-panel-card">
                <div class="ref-panel-title">{t('data_active_file_title', lang)}</div>
                <div style="font-size: 1.02rem; font-weight: 800; color: #142C25; direction: ltr; unicode-bidi: isolate; margin-bottom: 4px;">
                    {_html_escape(str(st.session_state.active_filename))}
                </div>
                <div style="font-size: 0.84rem; color: #52665F; margin-bottom: 12px;">
                    {_src_text} · {_rows_lbl}
                </div>
                <div class="ref-summary-row">
                    <span style="color:#52665F; font-weight:600;">{t('data_currency_label', lang)}</span>
                    <span style="color:#142C25; font-weight:800; direction:ltr;">{_html_escape(str(getattr(dataset, 'currency', 'USD')))}</span>
                </div>
                <div class="ref-summary-row">
                    <span style="color:#52665F; font-weight:600;">{t('data_date_range_label', lang)}</span>
                    <span style="color:#142C25; font-weight:700;">{_html_escape(str(_date_span_txt))}</span>
                </div>
                <div class="ref-summary-row">
                    <span style="color:#52665F; font-weight:600;">{t('data_cols_count_label', lang)}</span>
                    <span style="color:#142C25; font-weight:800; direction:ltr;">{_cols_count:,}</span>
                </div>
                <div class="ref-summary-row">
                    <span style="color:#52665F; font-weight:600;">{t('data_dup_rows', lang)}</span>
                    <span style="color:#142C25; font-weight:800; direction:ltr;">{_dup_cnt:,}</span>
                </div>
                <div class="ref-summary-row">
                    <span style="color:#52665F; font-weight:600;">{t('data_dropped_rows', lang)}</span>
                    <span style="color:#142C25; font-weight:800; direction:ltr;">{_drop_cnt:,}</span>
                </div>
                <div class="ref-summary-row">
                    <span style="color:#52665F; font-weight:600;">{t('data_cost_col', lang)}</span>
                    <span style="color:#142C25; font-weight:800;">{_cost_txt}</span>
                </div>
                <div class="ref-summary-row">
                    <span style="color:#52665F; font-weight:600;">{t('data_missing_cols_label', lang)}</span>
                    <span style="color:#047857; font-weight:700;">{_html_escape(_cols_txt)}</span>
                </div>
            </div>
            """)

            # Safe CSV Downloads + Remove File Action
            _clean_stem = Path(str(st.session_state.active_filename or "dataset")).stem
            _dl_c1, _dl_c2 = st.columns(2)
            with _dl_c1:
                st.download_button(
                    label=t("data_btn_download_clean", lang),
                    data=export_safe_csv_bytes(dataset.valid_df),
                    file_name=f"clean_{_clean_stem}.csv",
                    mime="text/csv",
                    use_container_width=True,
                    key="btn_download_clean_csv",
                )
            with _dl_c2:
                if not st.session_state.get("confirm_remove_dataset_pending", False):
                    if st.button(t("data_remove_btn", lang), use_container_width=True, key="btn_remove_dataset"):
                        st.session_state["confirm_remove_dataset_pending"] = True
                        st.rerun()

            if _drop_cnt > 0:
                st.download_button(
                    label=t("data_btn_download_rejected", lang),
                    data=export_safe_csv_bytes(_q_df),
                    file_name=f"rejected_{_clean_stem}.csv",
                    mime="text/csv",
                    use_container_width=True,
                    key="btn_download_rejected_csv",
                )

            if st.session_state.get("confirm_remove_dataset_pending", False):
                st.warning(t("data_remove_confirm_msg", lang))
                _rm1, _rm2 = st.columns(2)
                with _rm1:
                    if st.button(t("data_remove_confirm_yes", lang), type="primary", use_container_width=True, key="btn_remove_dataset_confirm"):
                        remove_active_dataset(st.session_state)
                        st.success(t("data_remove_success_msg", lang))
                        st.rerun()
                with _rm2:
                    if st.button(t("data_remove_confirm_no", lang), use_container_width=True, key="btn_remove_dataset_cancel"):
                        st.session_state["confirm_remove_dataset_pending"] = False
                        st.rerun()

        with d_col2:
            _col_profs = profile_dataset_columns(dataset)
            _col_badges = " ".join(
                f'<span style="display:inline-block; margin:2px 4px 2px 0; padding:3px 8px; border-radius:999px; font-size:0.75rem; background:#EAF6F1; color:#065F46; border:1px solid #C8D9CF;">'
                f'{_html_escape(str(c))} <small style="opacity:0.75;">({p.get("semantic_type", "text")})</small></span>'
                for c, p in list(_col_profs.items())[:40]
            )
            _avail_list = ", ".join(getattr(dataset, "available_analyses", []) or [])
            _miss_opt_list = ", ".join(getattr(dataset, "missing_optional_fields", []) or []) or t("data_all_req_present", lang)
            render_trusted_html(f"""
            <div class="ref-panel-card">
                <div class="ref-panel-title">{t('data_discovered_cols_title', lang)} ({len(_col_profs)})</div>
                <div style="margin-bottom: 10px;">{_col_badges}</div>
                <div class="ref-summary-row">
                    <span style="color:#52665F; font-weight:600;">{t('data_available_analyses_label', lang)}</span>
                    <span style="color:#047857; font-weight:700; direction:ltr;">{_html_escape(_avail_list)}</span>
                </div>
                <div class="ref-summary-row">
                    <span style="color:#52665F; font-weight:600;">{t('data_missing_optional_label', lang)}</span>
                    <span style="color:#92400E; font-weight:700; direction:ltr;">{_html_escape(_miss_opt_list)}</span>
                </div>
            </div>
            """)

        # Full-Column Interactive Preview: Search, Filter & Pagination
        st.markdown(f"#### {t('data_preview_title', lang)}")
        _preview_df = dataset.valid_df.copy()
        _all_cols = list(_preview_df.columns)
        _f_c1, _f_c2, _f_c3, _f_c4 = st.columns([2.8, 1.8, 1.8, 1.2])
        with _f_c1:
            _search_kw = st.text_input(
                t("data_search_placeholder", lang),
                placeholder=t("data_search_placeholder", lang),
                label_visibility="collapsed",
                key="data_preview_search_kw",
            ).strip()
        with _f_c2:
            _all_opt = t("data_filter_all", lang)
            _sel_fcol = st.selectbox(
                t("data_filter_col_label", lang),
                options=[_all_opt] + _all_cols,
                key="data_preview_filter_col",
            )
        with _f_c3:
            if _sel_fcol != _all_opt and _sel_fcol in _preview_df.columns:
                _uniq_vals = sorted(_preview_df[_sel_fcol].dropna().astype(str).unique().tolist())[:200]
                _sel_fval = st.selectbox(
                    t("data_filter_val_label", lang),
                    options=[_all_opt] + _uniq_vals,
                    key="data_preview_filter_val",
                )
            else:
                _sel_fval = _all_opt
                st.selectbox(
                    t("data_filter_val_label", lang),
                    options=[_all_opt],
                    disabled=True,
                    key="data_preview_filter_val_disabled",
                )
        with _f_c4:
            _page_size = st.selectbox(
                t("data_page_size_label", lang),
                options=[10, 25, 50],
                index=0,
                key="data_preview_page_size",
            )

        if _sel_fcol != _all_opt and _sel_fval != _all_opt and _sel_fcol in _preview_df.columns:
            _preview_df = _preview_df[_preview_df[_sel_fcol].astype(str) == str(_sel_fval)]
        if _search_kw:
            _kw_low = _search_kw.lower()
            _mask = _preview_df.apply(
                lambda col_s: col_s.astype(str).str.lower().str.contains(_kw_low, regex=False, na=False)
            ).any(axis=1)
            _preview_df = _preview_df[_mask]

        _total_filtered = len(_preview_df)
        if _total_filtered == 0:
            st.info(t("data_no_matching_rows", lang))
        else:
            _total_pages = max(1, (_total_filtered + _page_size - 1) // _page_size)
            _cur_page = int(st.session_state.get("data_preview_page_num", 1))
            _cur_page = max(1, min(_cur_page, _total_pages))
            _start_i = (_cur_page - 1) * _page_size
            _end_i = _start_i + _page_size

            st.dataframe(_preview_df.iloc[_start_i:_end_i], use_container_width=True, hide_index=True)

            _pg_c1, _pg_c2, _pg_c3 = st.columns([1.2, 3.6, 1.2])
            with _pg_c1:
                if st.button(t("data_prev_page", lang), disabled=(_cur_page <= 1), use_container_width=True, key="btn_data_prev_page"):
                    st.session_state["data_preview_page_num"] = _cur_page - 1
                    st.rerun()
            with _pg_c2:
                render_trusted_html(
                    f"<div style='text-align:center; font-size:0.84rem; color:#52665F; padding-top:8px; font-weight:600;'>"
                    f"{t('data_page_info', lang, page=_cur_page, total_pages=_total_pages, total_rows=f'{_total_filtered:,}')}"
                    f"</div>"
                )
            with _pg_c3:
                if st.button(t("data_next_page", lang), disabled=(_cur_page >= _total_pages), use_container_width=True, key="btn_data_next_page"):
                    st.session_state["data_preview_page_num"] = _cur_page + 1
                    st.rerun()

        # Data Quality & Quarantined Rows
        st.markdown(f"#### {t('data_quality_title', lang)}")
        if _drop_cnt == 0:
            st.success(t("data_quality_all_clean", lang))
        else:
            with st.expander(t("data_quarantined_title", lang, count=_drop_cnt), expanded=True):
                st.dataframe(_q_df, use_container_width=True, hide_index=True)
    else:
        render_trusted_html(f"""
        <div class="ref-panel-card">
            <div class="ref-panel-title">{t('data_active_file_title', lang)}</div>
            <div style="font-size: 0.92rem; color: #52665F; padding: 10px 0;">
                {t('no_dataset_loaded', lang)}
            </div>
        </div>
        """)

    # Developer-only Governance & Audit Diagnostics (strictly gated)
    if check_developer_authorization():
        with st.expander(f"🛠️ {t('dev_diagnostics_header', lang)}", expanded=False):
            audit_logger = AuditLogger.get_default_logger()
            events = audit_logger.query_events(user_id=st.session_state.user_id, limit=5)
            if events:
                st.json(events)


# -----------------------------------------------------------------------------
# View 3.5: 📄 Reports (Preview, Human Approval & Download)
# -----------------------------------------------------------------------------
elif active_view == "reports":
    if not st.session_state.dataset_loaded:
        render_trusted_html(f"""
        <div class="ref-panel-card">
            <div class="ref-panel-title">{t('reports_title', lang)}</div>
            <div style="font-size: 0.94rem; color: #52665F; line-height: 1.6;">
                {t('reports_need_data', lang)}
            </div>
        </div>
        """)
    else:
        _rds = DatasetManager.get_dataset(st.session_state.session_id)
        _rdf = _rds.valid_df
        _r_source = t("ds_badge_demo", lang) if _rds.is_synthetic else t("ds_badge_store", lang)
        _r_span = format_dataset_date_span(_rdf, lang) if len(_rdf) > 0 else "-"
        _r_metrics = compute_period_metrics(_rdf, _rds.has_cost_data)

        # 1. Prepare Report Preview Controls (Does NOT write any file until user approves)
        if not st.session_state.pending_approval:
            prep_c1, prep_c2 = st.columns([1.4, 2.6])
            with prep_c1:
                chosen_fmt = st.selectbox(
                    t("reports_format_label", lang),
                    options=["markdown", "csv"],
                    format_func=lambda f: "Markdown (.md)" if f == "markdown" else "CSV (.csv)",
                    key=f"reports_fmt_select_{lang}",
                )
            with prep_c2:
                st.markdown("<div style='height: 26px;'></div>", unsafe_allow_html=True)
                if st.button(t("reports_prepare_btn", lang), type="primary", use_container_width=True, key="btn_prepare_report_preview"):
                    _rep_curr = getattr(dataset, "currency", "USD")
                    _rev_str = format_currency_amount(_r_metrics['net_revenue'], _rep_curr)
                    _prof_str = format_currency_amount(_r_metrics['net_profit'], _rep_curr) if _r_metrics["net_profit"] is not None else t("kpi_profit_unavail", lang)
                    _marg_str = f"{_r_metrics['margin_pct']:.1f}%" if _r_metrics["margin_pct"] is not None else t("kpi_margin_na", lang)
                    _ord_str = f"{_r_metrics['total_orders']:,}"
                    _structured_sections = build_executive_report_sections(st.session_state.session_id, language=lang)
                    _report_args = {
                        "session_id": st.session_state.session_id,
                        "title": t("reports_default_title", lang),
                        "format": chosen_fmt,
                        "language": lang,
                        "sections": _structured_sections,
                    }
                    st.session_state.pending_approval = {
                        "title": t("reports_default_title", lang),
                        "data_source": _r_source,
                        "period": _r_span,
                        "dataset_fingerprint": st.session_state.get("dataset_fingerprint", ""),
                        "params_hash": compute_parameters_hash(_report_args),
                        "preview_rows": [
                            (t("ref_revenue_title", lang), _rev_str),
                            (t("ref_profit_title", lang), _prof_str),
                            (t("ref_margin_title", lang), _marg_str),
                            (t("ref_orders_title", lang), _ord_str),
                        ] + [(s["heading"], s["content"]) for s in _structured_sections[:3]],
                        "args": _report_args,
                    }
                    st.rerun()

        # 2. Pending Approval & Report Content Preview Card (Reference Reports Design)
        if st.session_state.pending_approval:
            pending = st.session_state.pending_approval
            _p_title = pending.get("title", t("reports_default_title", lang))
            _p_source = pending.get("data_source", _r_source)
            _p_period = pending.get("period", _r_span)
            _p_rows = pending.get("preview_rows") or []
            if not _p_rows:
                # Build preview rows from pending['args']['sections'] if staged from AI Analyst chat
                for sec in pending.get("args", {}).get("sections", []):
                    _p_rows.append((sec.get("heading", "-"), sec.get("content", "")))

            _preview_html = "".join(
                f'<div class="ref-summary-row">'
                f'<span style="color:#52665F; font-weight:600;">{lbl}</span>'
                f'<span style="color:#142C25; font-weight:800; direction:ltr; unicode-bidi:isolate;">{val}</span>'
                f'</div>'
                for lbl, val in _p_rows
            )

            render_trusted_html(f"""
            <div class="ref-panel-card">
                <div style="display:flex; align-items:center; justify-content:space-between; flex-wrap:wrap; gap:10px; margin-bottom:10px;">
                    <div>
                        <div style="font-size:1.12rem; font-weight:800; color:#142C25;">{_p_title}</div>
                        <div style="font-size:0.84rem; color:#52665F; margin-top:2px;">{_p_source} · {_p_period}</div>
                    </div>
                    <span class="status-badge badge-warning" style="padding:5px 12px; font-weight:700;">
                        {t('ref_pending_review', lang)}
                    </span>
                </div>
                {_preview_html}
            </div>
            """)

            rep_act1, rep_act2 = st.columns(2)
            with rep_act1:
                if st.button(t("reports_btn_approve", lang), type="primary", use_container_width=True, key="btn_reports_approve"):
                    _expected_fp = pending.get("dataset_fingerprint")
                    _current_fp = st.session_state.get("dataset_fingerprint", "")
                    if _expected_fp and _current_fp and _expected_fp != _current_fp:
                        st.session_state.pending_approval = None
                        st.error(t("msg_report_failed", lang, error="Active dataset changed after preview; please regenerate preview."))
                        st.rerun()
                    with st.spinner(t("spinner_authorizing_report", lang)):
                        auth_service = AuthorizationService.get_default_service()
                        ticket = auth_service.issue_ticket(
                            user_id=st.session_state.user_id,
                            session_id=st.session_state.session_id,
                            tool_name="generate_report",
                            params=pending["args"],
                            dataset_fingerprint=st.session_state.get("dataset_fingerprint", ""),
                        )

                        async def execute_approved_report_page():
                            client = RetailMindMCPClient(caller_user_id=st.session_state.user_id)
                            async with client:
                                call_args = dict(pending["args"], auth_ticket=ticket)
                                return await client.call_tool("generate_report", call_args)

                        result = asyncio.run(execute_approved_report_page())
                        if result.get("status") == "success":
                            st.session_state.pending_approval = None
                            st.session_state.last_generated_report = result.get("file_path")
                            st.session_state.session_reports.append({
                                "title": _p_title,
                                "format": pending.get("args", {}).get("format", "markdown"),
                                "file_path": result.get("file_path"),
                                "content_sha256": result.get("content_sha256"),
                                "data_source": _p_source,
                                "period": _p_period,
                                "created_at": format_current_date(lang),
                            })
                            st.success(t("reports_ready_badge", lang))
                            st.rerun()
                        else:
                            st.error(t("msg_report_failed", lang, error=result.get("message", "Blocked")))
            with rep_act2:
                if st.button(t("reports_btn_reject", lang), type="secondary", use_container_width=True, key="btn_reports_reject"):
                    st.session_state.pending_approval = None
                    AuditLogger.get_default_logger().log_event(
                        task_id=f"denial_{uuid.uuid4().hex[:6]}",
                        user_id=st.session_state.user_id,
                        session_id=st.session_state.session_id,
                        tool_name="generate_report",
                        action_type="WRITE",
                        decision="DENIED",
                        authorization_outcome="REJECTED_BY_USER_UI",
                        execution_status="BLOCKED",
                        reason_code="UI_USER_DENIED_APPROVAL",
                        transport="mcp",
                    )
                    st.rerun()

        # 3. Approved Reports for Current Session Only (Strict Session Isolation)
        if not st.session_state.session_reports:
            if not st.session_state.pending_approval:
                render_trusted_html(f"""
                <div class="ref-panel-card">
                    <div class="ref-panel-title">{t('reports_approved_title', lang)}</div>
                    <div style="font-size:0.90rem; color:#52665F;">{t('reports_empty_state', lang)}</div>
                </div>
                """)
        else:
            render_trusted_html(f"<div style='font-size:1.05rem; font-weight:800; color:#142C25; margin:14px 0 8px 0;'>{t('reports_approved_title', lang)}</div>")
            resolved_reports_dir = settings.reports_dir.resolve()
            for r_idx, rep in enumerate(reversed(st.session_state.session_reports)):
                raw_fp = rep.get("file_path")
                if not raw_fp:
                    continue
                rep_path = Path(raw_fp)
                if not rep_path.is_absolute():
                    rep_path = settings.workspace_root / rep_path
                try:
                    resolved_rep = rep_path.resolve()
                    if not resolved_rep.exists() or not resolved_rep.is_relative_to(resolved_reports_dir):
                        continue
                    raw_bytes = resolved_rep.read_bytes()
                    expected_sha = rep.get("content_sha256")
                    if expected_sha and hashlib.sha256(raw_bytes).hexdigest() != expected_sha:
                        continue
                    rep_bytes = raw_bytes.decode("utf-8")
                    rep_mime = "text/csv" if resolved_rep.suffix.lower() == ".csv" else "text/markdown"
                    render_trusted_html(f"""
                    <div class="ref-panel-card" style="margin-bottom:8px;">
                        <div style="display:flex; align-items:center; justify-content:space-between; flex-wrap:wrap; gap:10px;">
                            <div>
                                <div style="font-weight:800; font-size:1.0rem; color:#142C25;">{rep.get('title')}</div>
                                <div style="font-size:0.82rem; color:#52665F; margin-top:2px;">{rep.get('data_source')} · {rep.get('period')} · {rep.get('created_at')}</div>
                            </div>
                            <span class="status-badge badge-success" style="padding:4px 10px; font-weight:700;">{t('reports_ready_badge', lang)}</span>
                        </div>
                    </div>
                    """)
                    st.download_button(
                        label=f"⬇️ {t('reports_btn_download', lang)} ({resolved_rep.suffix.lstrip('.').upper()})",
                        data=rep_bytes,
                        file_name=resolved_rep.name,
                        mime=rep_mime,
                        key=f"btn_dl_session_rep_{r_idx}",
                    )
                except Exception:
                    continue


# -----------------------------------------------------------------------------
# View 4: 🧠 Persistent Memory Explorer
# -----------------------------------------------------------------------------
elif active_view == "memory":
    def _open_agent_from_history():
        st.session_state.current_view_key = "agent"
        st.session_state[f"nav_radio_widget_{st.session_state.language}"] = "agent"

    mem_manager = SQLiteMemoryManager()
    if not st.session_state.dataset_fingerprint:
        render_trusted_html(f"""
        <div class="ref-panel-card">
            <div class="ref-panel-title">{t('history_title', lang)}</div>
            <div style="font-size: 0.94rem; color: #52665F; line-height: 1.6;">
                {t('history_need_data', lang)}
            </div>
        </div>
        """)
    else:
        records = mem_manager.retrieve_relevant_context(
            user_id=st.session_state.user_id,
            dataset_fingerprint=st.session_state.dataset_fingerprint,
            limit=20,
        )
        _h_ds = DatasetManager.get_dataset(st.session_state.session_id)
        _h_source = t("ds_badge_demo", lang) if _h_ds.is_synthetic else t("ds_badge_store", lang)
        _h_fn = st.session_state.active_filename or "dataset.csv"

        search_c1, search_c2 = st.columns([3.5, 1.5])
        with search_c1:
            search_q = st.text_input(
                t("history_search_placeholder", lang),
                placeholder=t("history_search_placeholder", lang),
                label_visibility="collapsed",
                key=f"history_search_input_{lang}",
            ).strip().lower()
        with search_c2:
            st.button(
                t("history_btn_open_agent", lang),
                type="secondary",
                use_container_width=True,
                key="btn_history_open_agent",
                on_click=_open_agent_from_history,
            )

        filtered_records = [
            r for r in records
            if not search_q
            or search_q in str(r.get("query", "")).lower()
            or search_q in str(r.get("summary", "")).lower()
        ]

        render_trusted_html(
            f'<div style="font-size:0.84rem; color:#52665F; margin:4px 0 12px 0;">'
            f'{t("history_scope_note", lang, count=len(filtered_records))}'
            f'</div>'
        )

        if not records:
            render_trusted_html(f"""
            <div class="ref-panel-card">
                <div style="display:flex; align-items:center; justify-content:space-between; flex-wrap:wrap; gap:12px;">
                    <div>
                        <div style="font-weight:800; font-size:1.02rem; color:#142C25;">{t('history_title', lang)}</div>
                        <div style="font-size:0.88rem; color:#52665F; margin-top:4px;">{t('history_empty_state', lang)}</div>
                    </div>
                </div>
            </div>
            """)
        elif not filtered_records:
            render_trusted_html(f"""
            <div class="ref-panel-card">
                <div style="font-size:0.90rem; color:#52665F;">{t('history_no_matches', lang)}</div>
            </div>
            """)
        else:
            for idx, r in enumerate(filtered_records, 1):
                rec_date = str(r.get("created_at") or r.get("timestamp") or "")[:16].replace("T", " ")
                rec_title = str(r.get("query") or t("history_title", lang))
                rec_summary = str(r.get("summary") or "")
                render_trusted_html(f"""
                <div class="ref-panel-card" style="margin-bottom:8px;">
                    <div style="display:flex; align-items:center; justify-content:space-between; flex-wrap:wrap; gap:10px;">
                        <div>
                            <div style="font-weight:800; font-size:1.0rem; color:#142C25;">{rec_title}</div>
                            <div style="font-size:0.82rem; color:#52665F; margin-top:3px;">{_h_source} · {_h_fn} · {rec_date}</div>
                        </div>
                    </div>
                </div>
                """)
                with st.expander(t("history_btn_details", lang), expanded=(idx == 1)):
                    _clean_hist_summary = format_history_summary_for_user(rec_summary, lang)
                    st.markdown(f"**{_h_source} ({_h_fn})**\n\n" + _clean_hist_summary)

        # Developer-only SQLite Memory Diagnostics (strictly gated)
        if check_developer_authorization():
            with st.expander(f"🛠️ {t('dev_diagnostics_header', lang)}", expanded=False):
                st.markdown(t("lbl_active_user", lang, user_id=st.session_state.user_id))
                st.markdown(t("lbl_dataset_fingerprint", lang, fingerprint=st.session_state.dataset_fingerprint))
                for r in filtered_records:
                    if r.get("tool_calls"):
                        st.json({"task_id": r.get("task_id"), "tool_calls": r.get("tool_calls")})


# -----------------------------------------------------------------------------
# View 4.5: ⚙️ Settings (Session-Scoped Preferences, Privacy & About)
# -----------------------------------------------------------------------------
elif active_view == "settings":
    def _on_store_name_change():
        raw_name = st.session_state.get(f"settings_store_name_input_{st.session_state.language}", "")
        st.session_state.store_name = html.escape(raw_name.strip())

    def _on_settings_lang_change():
        chosen = st.session_state.get(f"settings_lang_select_{st.session_state.language}")
        if chosen in ("ar", "en") and chosen != st.session_state.language:
            st.session_state.language = chosen
            st.session_state.lang_selector_choice = "العربية" if chosen == "ar" else "English"

    def _on_theme_change():
        chosen = st.session_state.get(f"settings_theme_select_{st.session_state.language}", "light")
        if chosen in ("light", "dark", "auto"):
            st.session_state.ui_theme = chosen

    def _go_to_dataset_policy():
        st.session_state.current_view_key = "dataset"
        st.session_state[f"nav_radio_widget_{st.session_state.language}"] = "dataset"

    # Safely resolve active dataset for the current session (never raises NameError)
    _settings_dataset = None
    if st.session_state.get("dataset_loaded", False):
        try:
            _settings_dataset = DatasetManager.get_dataset(st.session_state.session_id)
        except Exception:
            _settings_dataset = None

    # 1. Store + 2. Language & Appearance
    s_top_c1, s_top_c2 = st.columns(2)
    with s_top_c1:
        render_trusted_html(f"""
        <div class="ref-panel-card" style="margin-bottom: 10px;">
            <div class="ref-panel-title">{t('settings_sec_store', lang)}</div>
            <div style="font-size: 0.84rem; color: #52665F;">{t('settings_session_note', lang)}</div>
        </div>
        """)
        st.text_input(
            t("settings_store_name", lang),
            value=html.unescape(st.session_state.get("store_name", "")),
            placeholder=t("settings_store_name_placeholder", lang),
            key=f"settings_store_name_input_{lang}",
            on_change=_on_store_name_change,
        )

    with s_top_c2:
        render_trusted_html(f"""
        <div class="ref-panel-card" style="margin-bottom: 10px;">
            <div class="ref-panel-title">{t('settings_sec_lang_theme', lang)}</div>
            <div style="font-size: 0.84rem; color: #52665F;">{t('settings_lang_desc', lang)}</div>
        </div>
        """)
        st.selectbox(
            t("settings_lang_label", lang),
            options=["ar", "en"],
            index=0 if lang == "ar" else 1,
            format_func=lambda v: "العربية" if v == "ar" else "English",
            key=f"settings_lang_select_{lang}",
            help=t("settings_lang_desc", lang),
            on_change=_on_settings_lang_change,
        )
        theme_opts = ["light", "dark", "auto"]
        cur_theme = st.session_state.get("ui_theme", "light")
        if cur_theme not in theme_opts:
            cur_theme = "light"
        theme_labels = {
            "light": t("settings_theme_light", lang),
            "dark": t("settings_theme_dark", lang),
            "auto": t("settings_theme_auto", lang),
        }
        st.selectbox(
            t("settings_theme_label", lang),
            options=theme_opts,
            index=theme_opts.index(cur_theme),
            format_func=lambda v: theme_labels.get(v, v),
            key=f"settings_theme_select_{lang}",
            help=t("settings_theme_desc", lang),
            on_change=_on_theme_change,
        )

    # 3. Data & Currency + 4. Memory & Privacy
    s_mid_c1, s_mid_c2 = st.columns(2)
    with s_mid_c1:
        _set_curr = getattr(_settings_dataset, "currency", "—") if _settings_dataset else "—"
        _set_file = html.escape(str(st.session_state.get("active_filename") or "")) if _settings_dataset else t("settings_not_loaded_val", lang)
        _set_rows = f"{len(_settings_dataset.valid_df):,}" if _settings_dataset else "0"
        render_trusted_html(f"""
        <div class="ref-panel-card">
            <div class="ref-panel-title">{t('settings_sec_data_curr', lang)}</div>
            <div class="ref-summary-row">
                <span style="color:#52665F; font-weight:600;">{t('settings_active_file_lbl', lang)}</span>
                <span style="color:#142C25; font-weight:700; direction:ltr;">{_set_file}</span>
            </div>
            <div class="ref-summary-row">
                <span style="color:#52665F; font-weight:600;">{t('settings_currency_label', lang)}</span>
                <span style="color:#047857; font-weight:800; direction:ltr;">{_set_curr}</span>
            </div>
            <div class="ref-summary-row">
                <span style="color:#52665F; font-weight:600;">{t('data_rows_unit', lang, count='')}</span>
                <span style="color:#142C25; font-weight:800; direction:ltr;">{_set_rows}</span>
            </div>
            <div style="font-size:0.78rem; color:#52665F; margin-top:8px;">{t('settings_currency_desc', lang)}</div>
        </div>
        """)
        st.button(
            t("settings_btn_data_policy", lang),
            type="secondary",
            use_container_width=True,
            key="btn_settings_data_policy",
            on_click=_go_to_dataset_policy,
        )

    with s_mid_c2:
        _is_trusted = is_trusted_local_session()
        _priv_desc = t("settings_privacy_desc_local", lang) if _is_trusted else t("settings_privacy_desc_demo", lang)
        try:
            _mem_mgr = SQLiteMemoryManager()
            _mem_count = len(
                _mem_mgr.retrieve_relevant_context(
                    user_id=st.session_state.user_id,
                    session_id=st.session_state.session_id,
                    dataset_fingerprint=st.session_state.get("dataset_fingerprint") or "",
                    limit=50,
                )
            )
        except Exception:
            _mem_count = 0
        render_trusted_html(f"""
        <div class="ref-panel-card">
            <div class="ref-panel-title">{t('settings_sec_mem_priv', lang)}</div>
            <div class="ref-summary-row">
                <span style="color:#52665F; font-weight:600;">{t('ref_memory_status', lang)}</span>
                <span style="color:#047857; font-weight:800; direction:ltr;">{_mem_count}</span>
            </div>
            <div class="ref-summary-row">
                <span style="color:#52665F; font-weight:600;">{t('settings_mem_records_lbl', lang)}</span>
                <span style="color:#142C25; font-weight:700; direction:ltr;">{_mem_count}</span>
            </div>
            <div class="ref-summary-row">
                <span style="color:#52665F; font-weight:600;">{t('ref_permission_status', lang)}</span>
                <span style="color:#047857; font-weight:700;">ask_on_write</span>
            </div>
            <div style="font-size:0.84rem; color:#52665F; line-height:1.55; margin-top:8px;">{_priv_desc}</div>
        </div>
        """)

    # 5. About RetailMind AI
    _lockup_b64 = _load_ui_asset_b64("logo-lockup.png") or _load_ui_asset_b64("logo-mark.png")
    _about_logo = (
        f'<img src="data:image/png;base64,{_lockup_b64}" alt="RetailMind AI" '
        'style="max-width: 190px; height: auto; background: #ffffff; border-radius: 12px; padding: 6px 10px; display: block; margin-bottom: 10px;" />'
        if _lockup_b64
        else ""
    )
    _store_line = (
        f'<div style="font-weight:700; font-size:0.92rem; color:#047857; margin-bottom:6px;">{st.session_state.store_name}</div>'
        if st.session_state.get("store_name")
        else ""
    )
    render_trusted_html(f"""
    <div class="ref-panel-card" style="margin-top: 10px;">
        <div class="ref-panel-title">{t('settings_about_title', lang)}</div>
        {_about_logo}
        {_store_line}
        <div style="font-size:0.86rem; color:#52665F; line-height:1.55;">{t('settings_about_desc', lang)}</div>
    </div>
    """)


# -----------------------------------------------------------------------------
# View 4.8: ❓ Help & Support (Guides, Searchable FAQs & Troubleshooting)
# -----------------------------------------------------------------------------
elif active_view == "help":
    q_cols = st.columns(4)
    nav_shortcuts = [
        ("dataset", t("ref_governance_title", lang), "btn_help_go_data"),
        ("overview", t("ref_performance_title", lang), "btn_help_go_overview"),
        ("agent", t("ref_analyst_title", lang), "btn_help_go_agent"),
        ("reports", t("reports_title", lang), "btn_help_go_reports"),
    ]
    for q_col, (target_v, lbl, b_key) in zip(q_cols, nav_shortcuts):
        with q_col:
            st.button(
                lbl,
                type="secondary",
                use_container_width=True,
                key=b_key,
                on_click=_navigate_to_view,
                args=(target_v,),
            )

    g_c1, g_c2 = st.columns(2)
    with g_c1:
        render_trusted_html(f"""
        <div class="ref-panel-card">
            <div class="ref-panel-title">{t('help_guide_csv_title', lang)}</div>
            <div style="font-size:0.88rem; color:#52665F; line-height:1.6;">{t('help_guide_csv_body', lang)}</div>
        </div>
        """)
    with g_c2:
        render_trusted_html(f"""
        <div class="ref-panel-card">
            <div class="ref-panel-title">{t('help_guide_ops_title', lang)}</div>
            <div style="font-size:0.88rem; color:#52665F; line-height:1.6;">{t('help_guide_ops_body', lang)}</div>
        </div>
        """)

    render_trusted_html(f"<div style='font-size:1.06rem; font-weight:800; color:#142C25; margin:8px 0;'>{t('help_faq_section', lang)}</div>")

    help_search = st.text_input(
        t("help_search_placeholder", lang),
        placeholder=t("help_search_placeholder", lang),
        label_visibility="collapsed",
        key=f"help_search_input_{lang}",
    ).strip().lower()

    faqs = {
        "ar": [
            ("كيف أبدأ؟", "من الصفحة الرئيسية اضغط «تجربة البيانات التجريبية» لتحميل بيانات العينة الفورية، أو انتقل إلى «بيانات المتجر» لرفع ملف CSV الخاص بمتجرك في الوضع المحلي الموثوق."),
            ("ما أعمدة CSV المطلوبة والحدود المسموحة؟", "الأعمدة الأساسية المطلوبة هي: date، product، quantity، unit_price. الأعمدة الاختيارية: unit_cost، category، region، order_id. الصيغة المدعومة هي CSV فقط بحد أقصى 10 MB و50,000 صف."),
            ("هل يمكن رفع ملف خاص في العرض العام؟", "لا. في وضع العرض العام (Public Demo) يُسمح فقط بالبيانات التجريبية المعتمدة لحماية الخصوصية. رفع الملفات الخاصة متاح فقط في الوضع المحلي الموثوق (Trusted Local)."),
            ("لماذا قد لا يظهر إجمالي الربح أو هامش الربح؟", "يُحسب إجمالي الربح والهامش فقط عندما يحتوي الملف على عمود التكلفة (unit_cost). إذا كان عمود التكلفة مفقودًا، يعرض النظام صافي المبيعات والطلبات بدقة ويُظهر حالة «غير متوفرة» للربح دون تخمين."),
            ("ماذا أفعل عند فشل رفع ملف أو رفض تقرير؟", "تأكد من أن الملف بصيغة CSV ويحتوي الأعمدة الأربعة الأساسية ولا يتجاوز 10 MB أو 50,000 صف. عند فشل أي رفع جديد يبقى ملفك النشط محفوظًا دون فقدان. كما تُحجب أي ادعاءات رقمية في التقارير لا تطابق نتائج الأدوات."),
            ("كيف تُحفظ التحليلات والتفضيلات وما قيود الخصوصية؟", "تحفظ التحليلات في سجل الجلسة معزولة برقم الجلسة وبصمة الملف النشط، وتُحفظ التفضيلات (اسم المتجر والمظهر) للجلسة الحالية فقط. في التشغيل الحي مع الذكاء الاصطناعي قد تُرسل الاستعلامات ونتائج الأدوات لخدمة الذكاء الاصطناعي المعتمدة."),
        ],
        "en": [
            ("How do I start?", "On the Welcome page, click 'Try sample data' to load the ready demo dataset immediately, or open 'Store Data' to upload your own CSV file in Trusted Local mode."),
            ("What CSV columns and limits are supported?", "Required columns: date, product, quantity, unit_price. Optional columns: unit_cost, category, region, order_id. Only CSV files up to 10 MB and 50,000 rows are supported."),
            ("Can I upload a private file in Public Demo?", "No. In Public Demo mode, only the approved synthetic sample dataset is allowed to protect user privacy. Custom CSV uploads are restricted to Trusted Local mode."),
            ("Why might Gross Profit or Gross Margin be unavailable?", "Gross Profit and Gross Margin are computed only when unit_cost is present in the dataset. Without cost data, Net Sales and Orders remain accurate and Profit is clearly marked unavailable."),
            ("How do I resolve upload, analysis, or report errors?", "Ensure the file is valid UTF-8/Latin-1 CSV with all 4 required columns within 10 MB / 50,000 rows. If an upload fails, your active dataset remains untouched. Reports with ungrounded numbers are automatically blocked."),
            ("How are analyses and preferences saved, and what are the privacy limits?", "Saved analyses are strictly isolated per session and active file fingerprint, and preferences (Store Name, Appearance) apply to the current browser session only. In live AI mode, queries and tool outputs may be sent to the configured AI service."),
        ],
    }

    matched_faqs = [
        (q, a) for q, a in faqs[lang]
        if not help_search or help_search in q.lower() or help_search in a.lower()
    ]

    if not matched_faqs:
        render_trusted_html(f'<div class="ref-panel-card"><div style="color:#52665F;">{t("help_no_matches", lang)}</div></div>')
    else:
        for idx, (q, a) in enumerate(matched_faqs):
            with st.expander(q, expanded=(idx == 0 and bool(help_search))):
                st.markdown(a)


# -----------------------------------------------------------------------------
# View 5: 🛡️ Security & Audit Trail
# -----------------------------------------------------------------------------
elif active_view == "audit":
    if not check_developer_authorization():
        # Level 2 Isolation: 403 Forbidden Screen for Unauthorized Users
        render_trusted_html(
            f"""
            <div style="background: #ffffff; border: 1px solid #fee2e2; border-radius: 14px; padding: 36px 24px; margin: 24px 0; box-shadow: 0 4px 16px rgba(239, 68, 68, 0.06); text-align: center;">
                <div style="background: #fef2f2; border: 1px solid #fecaca; width: 68px; height: 68px; border-radius: 50%; display: inline-flex; align-items: center; justify-content: center; margin-bottom: 16px; color: #dc2626;">
                    {get_svg_icon('shield_check', size=34, color='#dc2626')}
                </div>
                <div style="font-size: 1.45rem; font-weight: 800; color: #0f172a; margin-bottom: 8px;">{t('forbidden_title', lang)}</div>
                <div style="color: #64748b; font-size: 0.92rem; max-width: 600px; margin: 0 auto 20px auto; line-height: 1.6;">
                    {t('forbidden_desc', lang)}
                </div>
            </div>
            """
        )

        col1, col2, col3 = st.columns([1, 2, 1])
        with col2:
            if not is_local_interface_bound():
                st.caption(t("dev_mode_err_public_binding", lang))
                if st.button(t("forbidden_btn_return", lang), use_container_width=True, key="btn_return_overview"):
                    st.session_state.current_view_key = "overview"
                    try:
                        st.query_params["view"] = "overview"
                    except Exception:
                        pass
                    st.rerun()
            else:
                with st.container(border=True):
                    st.markdown(f"#### {t('forbidden_login_box_title', lang)}")
                    dev_pw = st.text_input(
                        t("dev_mode_secret_input", lang),
                        type="password",
                        placeholder=t("dev_mode_secret_placeholder", lang),
                        key="forbidden_page_secret_input",
                    )
                    btn_col1, btn_col2 = st.columns([1, 1])
                    with btn_col1:
                        if st.button(t("forbidden_login_btn", lang), use_container_width=True, type="primary", key="btn_unlock_dev"):
                            configured_secret = os.getenv("RETAILMIND_LOCAL_DEV_SECRET")
                            if dev_pw and configured_secret and hmac.compare_digest(dev_pw, configured_secret):
                                st.session_state.local_dev_token = dev_pw
                                st.session_state.current_view_key = "audit"
                                st.success(t("dev_mode_success_auth", lang))
                                st.rerun()
                            else:
                                st.error(t("dev_mode_err_invalid", lang))
                    with btn_col2:
                        if st.button(t("forbidden_btn_return", lang), use_container_width=True, key="btn_return_overview"):
                            st.session_state.current_view_key = "overview"
                            try:
                                st.query_params["view"] = "overview"
                            except Exception:
                                pass
                            st.rerun()
    else:
        st.title(t("audit_title", lang))
        st.caption(t("audit_caption", lang))

        audit_logger = AuditLogger.get_default_logger()
        events = audit_logger.query_events(user_id=st.session_state.user_id, limit=50)

        db_path_info = t("lbl_db_location", lang, path=audit_logger.db_path)
        render_trusted_html(
            f"""
            <div style="display: flex; align-items: center; justify-content: space-between; flex-wrap: wrap; gap: 10px; margin-bottom: 16px;">
                <div style="color: #64748b; font-size: 0.82rem;">{db_path_info}</div>
                <div class="status-badge badge-info">{t("lbl_recent_events", lang, count=len(events))}</div>
            </div>
            """
        )

        if not events:
            st.info(t("info_no_events", lang))
        else:
            display_data = []
            for e in events:
                display_data.append({
                    t("col_timestamp", lang): e["timestamp"],
                    t("col_tool", lang): e["tool_name"],
                    t("col_action", lang): e["action_type"],
                    t("col_decision", lang): e["decision"],
                    t("col_outcome", lang): e["authorization_outcome"],
                    t("col_reason", lang): e["reason_code"],
                    t("col_transport", lang): e["transport"],
                    t("col_task_id", lang): e["task_id"],
                })
            st.dataframe(pd.DataFrame(display_data), use_container_width=True)
