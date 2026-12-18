"""RetailMind AI — Deterministic Financial Grounding & Context-Aware Validator.

Phase 4.3 enhancements:
- Deterministic derived metrics (AOV, growth %, revenue share %, gross margin %, return rate %)
- Claim classification distinguishing unbacked cost claims vs general/conditional recommendations
- Context-aware number binding (metric type, entity, period, session, currency, availability)
- Full support for Phase 4.2 outputs (returns_metrics, gross_profit, gross_margin_percentage, date_filter)
"""

from __future__ import annotations

import calendar
import json
import re
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple

from src.retailmind.data.metrics_registry import (
    CURRENCY_SYMBOLS,
    METRIC_REGISTRY,
    format_currency_value,
    get_metric_tolerance,
)

_UNBACKED_CONCEPT_SPECS = [
    {
        "key": "shipping",
        "en_label": "shipping/freight costs",
        "ar_label": "تكاليف الشحن أو التوصيل",
        "col_keywords": ("shipping", "freight", "delivery", "شحن", "توصيل"),
        "text_keywords": (
            "shipping", "freight", "delivery cost", "delivery fee",
            "تكلفة الشحن", "تكاليف الشحن", "رسوم الشحن", "الشحن", "تكاليف التوصيل",
        ),
    },
    {
        "key": "expenses",
        "en_label": "operating expenses/overhead",
        "ar_label": "المصروفات التشغيلية أو النفقات",
        "col_keywords": ("expense", "opex", "overhead", "rent", "salary", "payroll", "مصروف", "مصاريف", "نفقات"),
        "text_keywords": (
            "operating expense", "operating cost", "overhead", "opex", "expenses",
            "المصروفات", "مصروفات", "المصاريف", "مصاريف", "نفقات تشغيلية", "التكاليف التشغيلية",
        ),
    },
    {
        "key": "taxes",
        "en_label": "taxes/VAT",
        "ar_label": "الضرائب أو ضريبة القيمة المضافة",
        "col_keywords": ("tax", "vat", "ضريب"),
        "text_keywords": ("tax", "taxes", "vat", "ضريبة", "ضرائب", "الضرائب", "الضريبة"),
    },
    {
        "key": "marketing",
        "en_label": "marketing/advertising spend",
        "ar_label": "تكاليف التسويق أو الإعلانات",
        "col_keywords": ("marketing", "ad_spend", "ads", "تسويق", "اعلان"),
        "text_keywords": ("marketing cost", "ad spend", "advertising", "marketing spend", "تكاليف التسويق", "تكلفة التسويق", "الإعلانات"),
    },
]

_UNAVAILABILITY_MARKERS = (
    "not available", "unavailable", "not in the dataset", "not present",
    "missing", "does not contain", "doesn't contain", "no data", "not provided",
    "not included", "cannot determine", "cannot calculate",
    "excluding", "does not include", "doesn't include", "without", "not accounting for",
    "غير متوفر", "غير متوفرة", "غير موجود", "غير موجودة", "لا يحتوي",
    "لا تتوفر", "ليست متوفرة", "غير مدرج", "غير مدرجة", "لا توجد بيانات",
    "غير متاح", "غير متاحة", "لا يتضمن", "مفقود", "مفقودة",
    "لا تشمل", "لا يشمل", "لا تتضمن", "دون خصم", "بدون خصم", "بدون احتساب", "باستثناء",
)

_RECOMMENDATION_MARKERS = (
    "consider", "recommend", "suggest", "could offer", "could run", "might",
    "try offering", "bundle", "bundles", "strategy", "focus on", "prioritize",
    "نوصي", "نقترح", "يمكن", "يُنصح", "ينصح", "فكر في", "دراسة", "تقديم", "حزم", "عروض", "استراتيجية",
)

_FACTUAL_COST_CLAIM_MARKERS = (
    "cost was", "costs were", "cost is", "costs are", "totaled", "amounted to",
    "after deducting", "deducting", "minus", "true net profit", "actual net profit",
    "بلغت", "تكلفة", "تكاليف", "بعد خصم", "بخصم", "صافي الربح الحقيقي", "صافي الربح الفعلي",
)

_REVENUE_KEYWORDS = ("revenue", "sales", "المبيعات", "الإيرادات", "إيرادات", "مبيعات")
_PROFIT_KEYWORDS = ("gross profit", "net profit", "profit", "إجمالي الربح", "صافي الربح", "الربح", "أرباح", "ربح")
_MARGIN_KEYWORDS = ("margin", "هامش")
_AOV_KEYWORDS = ("average order value", "aov", "avg order", "متوسط قيمة الطلب", "متوسط الطلب")
_RETURNS_KEYWORDS = ("return", "returns", "refund", "refunded", "مرتجع", "مرتجعات", "المرتجعات", "مسترد", "مستردة")
_GROWTH_KEYWORDS = ("growth", "grew", "increase", "increased", "decrease", "decreased", "delta", "change", "نمو", "تغير", "زيادة", "ارتفعت", "ارتفاع", "انخفاض", "انخفضت", "فرق", "بمقدار", "مقارنة")
_SHARE_KEYWORDS = ("share", "contribution", "مساهمة", "نسبة من", "حصة", "من إجمالي", "of total")

_NON_USD_CURRENCY_PATTERN = re.compile(
    r"(?:€|\bEUR\b|£|\bGBP\b|\bSAR\b|\bAED\b|\bYER\b|ريال|يورو|جنيه)",
    re.IGNORECASE,
)

_MONTH_NAME_MAP = {
    "january": 1, "jan": 1, "يناير": 1,
    "february": 2, "feb": 2, "فبراير": 2,
    "march": 3, "mar": 3, "مارس": 3,
    "april": 4, "apr": 4, "أبريل": 4, "ابريل": 4,
    "may": 5, "مايو": 5,
    "june": 6, "jun": 6, "يونيو": 6,
    "july": 7, "jul": 7, "يوليو": 7,
    "august": 8, "aug": 8, "أغسطس": 8, "اغسطس": 8,
    "september": 9, "sep": 9, "sept": 9, "سبتمبر": 9,
    "october": 10, "oct": 10, "أكتوبر": 10, "اكتوبر": 10,
    "november": 11, "nov": 11, "نوفمبر": 11,
    "december": 12, "dec": 12, "ديسمبر": 12,
}

_INCREASE_KEYWORDS = ("grew", "growth", "increase", "increased", "rose", "نمو", "زيادة", "ارتفع", "ارتفعت", "ارتفاع")
_DECREASE_KEYWORDS = ("decrease", "decreased", "drop", "dropped", "declined", "fell", "انخفاض", "انخفض", "انخفضت", "تراجع", "تراجعت", "هبوط")


@dataclass(frozen=True)
class GroundedFact:
    value: float
    metric_type: str  # revenue, gross_sales, profit, margin, aov, returns_value, returns_impact, returns_rate, share, growth, comparison_delta, count
    kind: str         # "currency" or "pct" or "other"
    entity: Optional[str] = None
    period: Optional[Tuple[str, str]] = None
    session_id: Optional[str] = None
    comparison_periods: Optional[Tuple[Tuple[str, str], Tuple[str, str]]] = None
    metric_id: str = ""
    currency: Optional[str] = None
    dataset_fingerprint: Optional[str] = None


def _parse_period_from_label(label: Optional[str]) -> Optional[Tuple[str, str]]:
    if not label or not isinstance(label, str):
        return None
    m = re.search(r"(\d{4}-\d{2}-\d{2})\s+to\s+(\d{4}-\d{2}-\d{2})", label)
    if m:
        return (m.group(1), m.group(2))
    return None


def _parse_period_from_date_filter(df_obj: Any) -> Optional[Tuple[str, str]]:
    if not isinstance(df_obj, dict):
        return None
    s = df_obj.get("start_date")
    e = df_obj.get("end_date")
    if s and e:
        return (str(s), str(e))
    if s:
        return (str(s), "9999-12-31")
    if e:
        return ("0000-01-01", str(e))
    return None


def _extract_period_summary_record(obs: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Normalizes single-period aggregate metrics from summarize_sales or ungrouped analyze_data."""
    if not isinstance(obs, dict) or obs.get("truncated"):
        return None
    p = _parse_period_from_date_filter(obs.get("date_filter"))
    curr = str(obs.get("currency") or "USD").upper()
    flt_list = obs.get("filters") or obs.get("applied_filters") or []
    flt_key = json.dumps(flt_list, sort_keys=True, default=str)

    if "net_revenue" in obs and "profit_metrics" in obs and isinstance(obs.get("net_revenue"), (int, float)) and not obs.get("groups"):
        pm = obs.get("profit_metrics") or {}
        gp = pm.get("gross_profit", pm.get("net_profit")) if pm.get("available") else None
        gm = pm.get("gross_margin_percentage") if pm.get("available") else None
        return {
            "source": "summarize_sales",
            "period": p,
            "currency": curr,
            "session_id": obs.get("session_id"),
            "dataset_fingerprint": obs.get("dataset_fingerprint"),
            "filters_list": flt_list if isinstance(flt_list, list) else [],
            "filters_key": flt_key,
            "group_by": tuple(obs.get("group_by") or []),
            "schema_key": "summarize_sales",
            "net_revenue": float(obs["net_revenue"]),
            "gross_profit": float(gp) if isinstance(gp, (int, float)) and not isinstance(gp, bool) else None,
            "gross_margin_percentage": float(gm) if isinstance(gm, (int, float)) and not isinstance(gm, bool) else None,
            "net_units": obs.get("net_units"),
            "total_orders": obs.get("total_orders"),
            "sales_records": None,
            "row_count_matched": None,
            "returns_metrics": obs.get("returns_metrics") if isinstance(obs.get("returns_metrics"), dict) else None,
        }

    if (
        isinstance(obs.get("results"), list)
        and len(obs["results"]) == 1
        and "row_count_matched" in obs
        and not obs.get("group_by")
        and isinstance(obs["results"][0], dict)
    ):
        row = obs["results"][0]
        rev = row.get("net_revenue", row.get("revenue"))
        if not isinstance(rev, (int, float)) or isinstance(rev, bool):
            return None
        gp = row.get("gross_profit", row.get("net_profit"))
        gm = row.get("gross_margin_percentage", row.get("gross_margin"))
        units = row.get("net_units", row.get("units"))
        orders = row.get("unique_orders", row.get("total_orders", row.get("orders")))
        sales_recs = row.get("sales_records", row.get("sales_count"))
        return {
            "source": "analyze_data",
            "period": p,
            "currency": curr,
            "session_id": obs.get("session_id"),
            "dataset_fingerprint": obs.get("dataset_fingerprint"),
            "filters_list": flt_list if isinstance(flt_list, list) else [],
            "filters_key": flt_key,
            "group_by": (),
            "schema_key": ",".join(sorted(str(k) for k in row.keys())),
            "net_revenue": float(rev),
            "gross_profit": float(gp) if isinstance(gp, (int, float)) and not isinstance(gp, bool) else None,
            "gross_margin_percentage": float(gm) if isinstance(gm, (int, float)) and not isinstance(gm, bool) else None,
            "net_units": units,
            "total_orders": orders,
            "sales_records": sales_recs,
            "row_count_matched": obs.get("row_count_matched"),
            "returns_metrics": obs.get("returns_metrics") if isinstance(obs.get("returns_metrics"), dict) else None,
        }

    return None


def _is_bounded_period(p: Optional[Tuple[str, str]]) -> bool:
    return bool(p and p[0] != "0000-01-01" and p[1] != "9999-12-31")


def _period_contains(outer_p: Optional[Tuple[str, str]], inner_p: Optional[Tuple[str, str]]) -> Tuple[bool, bool]:
    """Returns (contains, strictly_wider_period) for period containment checks."""
    outer_unbounded = not _is_bounded_period(outer_p)
    inner_unbounded = not _is_bounded_period(inner_p)
    if outer_unbounded:
        return True, not inner_unbounded
    if inner_unbounded:
        return False, False
    assert outer_p is not None and inner_p is not None
    contains = outer_p[0] <= inner_p[0] and outer_p[1] >= inner_p[1]
    strict = contains and (outer_p[0] < inner_p[0] or outer_p[1] > inner_p[1])
    return contains, strict


def _format_scope_label(rec: Dict[str, Any], language: str) -> str:
    is_ar = language == "ar"
    p = rec.get("period")
    p_lbl = f"{p[0]} .. {p[1]}" if _is_bounded_period(p) else ("كامل البيانات" if is_ar else "Full Dataset")
    flt_list = rec.get("filters_list") or []
    if flt_list:
        flt_parts = []
        for f in flt_list:
            if isinstance(f, dict):
                col = f.get("column", "")
                val = f.get("value", "")
                op = f.get("op", "eq")
                flt_parts.append(f"{col}={val}" if op == "eq" else f"{col} {op} {val}")
        if flt_parts:
            return f"{p_lbl} ({'، '.join(flt_parts) if is_ar else ', '.join(flt_parts)})"
    return p_lbl


def _order_period_records(
    period_recs: List[Dict[str, Any]],
) -> List[Tuple[Optional[Tuple[str, str]], Dict[str, Any]]]:
    """Preserves both bounded (filtered/unfiltered) and unscoped/full-dataset records without dropping any."""
    by_key: Dict[Tuple[Optional[Tuple[str, str]], str, str, str], Dict[str, Any]] = {}
    for r in period_recs:
        p = r["period"] if _is_bounded_period(r["period"]) else None
        k = (p, r["filters_key"], r["currency"], str(r.get("dataset_fingerprint") or ""))
        by_key[k] = r
    bounded = [(k[0], v) for k, v in by_key.items() if k[0] is not None]
    unscoped = [(None, v) for k, v in by_key.items() if k[0] is None]
    bounded.sort(key=lambda kv: (kv[0][0], kv[0][1], kv[1]["filters_key"]))  # type: ignore[index]
    return bounded + unscoped


def _is_superset_scope(den_rec: Dict[str, Any], num_rec: Dict[str, Any]) -> bool:
    if den_rec is num_rec:
        return False
    if den_rec["currency"] != num_rec["currency"]:
        return False
    if den_rec.get("session_id") and num_rec.get("session_id") and den_rec["session_id"] != num_rec["session_id"]:
        return False
    if den_rec.get("dataset_fingerprint") and num_rec.get("dataset_fingerprint") and den_rec["dataset_fingerprint"] != num_rec["dataset_fingerprint"]:
        return False
    den_flt = den_rec.get("filters_list") or []
    num_flt = num_rec.get("filters_list") or []
    p_contains, p_strict = _period_contains(den_rec.get("period"), num_rec.get("period"))
    if not p_contains:
        return False
    if not den_flt and num_flt:
        return True
    if den_rec["filters_key"] == num_rec["filters_key"] and p_strict:
        return True
    return False


def _compute_subset_share_records(
    period_recs: List[Dict[str, Any]],
    language: str = "ar",
) -> List[Dict[str, Any]]:
    """Computes deterministic revenue share of compatible subset records against wider superset records."""
    ordered = [r for _, r in _order_period_records(period_recs)]
    out: List[Dict[str, Any]] = []
    seen: set[Tuple[str, str, str]] = set()
    for num_rec in ordered:
        for den_rec in ordered:
            if not _is_superset_scope(den_rec, num_rec):
                continue
            num_lbl = _format_scope_label(num_rec, language)
            den_lbl = _format_scope_label(den_rec, language)
            key = (num_lbl, den_lbl, num_rec["currency"])
            if key in seen:
                continue
            seen.add(key)
            den_rev = float(den_rec["net_revenue"])
            num_rev = float(num_rec["net_revenue"])
            share_pct = round((num_rev / den_rev) * 100.0, 2) if den_rev > 0 else None
            out.append({
                "num_rec": num_rec,
                "den_rec": den_rec,
                "num_label": num_lbl,
                "den_label": den_lbl,
                "num_revenue": num_rev,
                "den_revenue": den_rev,
                "currency": num_rec["currency"],
                "share_pct": share_pct,
            })
    return out


def _compute_consecutive_period_growths(
    ordered_items: List[Tuple[Optional[Tuple[str, str]], Dict[str, Any]]],
) -> List[Dict[str, Any]]:
    """Computes deterministic consecutive growth between compatible non-overlapping periods."""
    rows: List[Dict[str, Any]] = []
    if len(ordered_items) < 2 or not all(p is not None for p, _ in ordered_items):
        return rows
    for idx_p in range(len(ordered_items) - 1):
        p_a, r_a = ordered_items[idx_p]
        p_b, r_b = ordered_items[idx_p + 1]
        if p_a is None or p_b is None or p_a[1] >= p_b[0]:
            continue
        if (
            r_a["currency"] != r_b["currency"]
            or r_a["filters_key"] != r_b["filters_key"]
            or r_a["group_by"] != r_b["group_by"]
            or (r_a["dataset_fingerprint"] and r_b["dataset_fingerprint"] and r_a["dataset_fingerprint"] != r_b["dataset_fingerprint"])
        ):
            continue
        rev_a, rev_b = float(r_a["net_revenue"]), float(r_b["net_revenue"])
        delta = round(rev_b - rev_a, 2)
        g_pct = round((delta / rev_a) * 100.0, 2) if rev_a > 0 else None
        rows.append({
            "p_a": p_a,
            "p_b": p_b,
            "currency": r_a["currency"],
            "delta": delta,
            "growth_pct": g_pct,
        })
    return rows


def _infer_unambiguous_year(observations: List[Dict[str, Any]]) -> Optional[int]:
    """Infers a default year ONLY when all observed period/date years agree on a single year."""
    years: set[int] = set()
    for obs in observations or []:
        if not isinstance(obs, dict):
            continue
        df_obj = obs.get("date_filter")
        if isinstance(df_obj, dict):
            for k in ("start_date", "end_date"):
                val = df_obj.get(k)
                if isinstance(val, str):
                    m = re.match(r"^(20\d{2})-", val.strip())
                    if m:
                        years.add(int(m.group(1)))
        for p_key in ("period_a", "period_b"):
            p_obj = obs.get(p_key)
            if isinstance(p_obj, dict):
                for k in ("start_date", "end_date", "label"):
                    val = p_obj.get(k)
                    if isinstance(val, str):
                        for ym in re.findall(r"\b(20\d{2})\b", val):
                            years.add(int(ym))
        if isinstance(obs.get("results"), list) and not obs.get("truncated"):
            for row in obs["results"]:
                if isinstance(row, dict) and isinstance(row.get("date"), str):
                    m = re.match(r"^(20\d{2})-", row["date"].strip())
                    if m:
                        years.add(int(m.group(1)))
    return next(iter(years)) if len(years) == 1 else None


def _extract_periods_from_clause(
    clause: str,
    default_year: Optional[int] = None,
) -> List[Tuple[str, str]]:
    """Extracts explicit ranges, dates, quarters, calendar months, or years in order of appearance."""
    found: List[Tuple[int, Tuple[str, str]]] = []
    consumed_spans: List[Tuple[int, int]] = []

    # 1. Explicit custom/weekly ranges: YYYY-MM-DD to/.. YYYY-MM-DD
    for m in re.finditer(r"\b(\d{4}-\d{2}-\d{2})\s*(?:to|\.\.|إلى|حتى|-)\s*(\d{4}-\d{2}-\d{2})\b", clause):
        d1, d2 = m.group(1), m.group(2)
        if d1 <= d2:
            found.append((m.start(), (d1, d2)))
            consumed_spans.append((m.start(), m.end()))

    # 2. Explicit single YYYY-MM-DD dates (not part of an already matched range)
    for m in re.finditer(r"\b(\d{4}-\d{2}-\d{2})\b", clause):
        if any(s <= m.start() and m.end() <= e for s, e in consumed_spans):
            continue
        d = m.group(1)
        found.append((m.start(), (d, d)))

    years_in_clause = re.findall(r"\b(20\d{2})\b", clause)
    yr_for_clause: Optional[int] = int(years_in_clause[0]) if len(set(years_in_clause)) == 1 else default_year
    cl_low = clause.lower()

    # 3. Quarter expressions (Q1..Q4 / الربع الأول..الربع الرابع)
    quarter_patterns = [
        (r"\b(?:q1|الربع الأول)\b", (1, 3)),
        (r"\b(?:q2|الربع الثاني)\b", (4, 6)),
        (r"\b(?:q3|الربع الثالث)\b", (7, 9)),
        (r"\b(?:q4|الربع الرابع)\b", (10, 12)),
    ]
    for q_pat, (m_start, m_end) in quarter_patterns:
        for m in re.finditer(q_pat, cl_low):
            if yr_for_clause is not None:
                last_d = calendar.monthrange(yr_for_clause, m_end)[1]
                found.append((m.start(), (f"{yr_for_clause:04d}-{m_start:02d}-01", f"{yr_for_clause:04d}-{m_end:02d}-{last_d:02d}")))

    # 4. Month names (resolved only when year is explicit in clause or unambiguously inferred)
    for name, month_num in _MONTH_NAME_MAP.items():
        if name.isascii():
            pattern = rf"(?<![a-z0-9_]){re.escape(name)}(?![a-z0-9_])"
        else:
            pattern = rf"(?:(?<=^)|(?<=[\s(\[،.])|(?<=[\s(\[،.][وبلك])){re.escape(name)}(?![\u0600-\u06FF])"
        for m in re.finditer(pattern, cl_low):
            if yr_for_clause is not None:
                last_day = calendar.monthrange(yr_for_clause, month_num)[1]
                p_tuple = (f"{yr_for_clause:04d}-{month_num:02d}-01", f"{yr_for_clause:04d}-{month_num:02d}-{last_day:02d}")
                found.append((m.start(), p_tuple))

    # 5. Standalone years (when clause compares whole years without sub-year dates/months/quarters)
    if not found and years_in_clause:
        for m in re.finditer(r"\b(20\d{2})\b", clause):
            yr_val = int(m.group(1))
            found.append((m.start(), (f"{yr_val:04d}-01-01", f"{yr_val:04d}-12-31")))

    found.sort(key=lambda x: x[0])
    deduped: List[Tuple[str, str]] = []
    for _, p_tup in found:
        if p_tup not in deduped:
            deduped.append(p_tup)
    return deduped


def _extract_ordered_comparison_pair(
    clause: str,
    clause_periods: List[Tuple[str, str]],
) -> Optional[Tuple[Tuple[str, str], Tuple[str, str]]]:
    """Determines ordered (baseline_period, target_period) when 2+ periods appear in a comparison clause."""
    if len(clause_periods) < 2:
        return None
    cl_low = clause.lower()
    # Explicit "from A to B" / "من A إلى B" overrides earlier non-comparison periods in the same sentence
    if len(clause_periods) >= 3 and re.search(r"\bfrom\b|\bمن\b", cl_low):
        return (clause_periods[-2], clause_periods[-1])
    # Phrasings like "Feb compared to Jan" / "في فبراير مقارنة بيناير" place target before baseline
    if any(marker in cl_low for marker in ("compared to", "compared with", "مقارنة ب", "مقارنة مع")):
        return (clause_periods[1], clause_periods[0])
    return (clause_periods[0], clause_periods[1])


def _periods_overlap(p1: Tuple[str, str], p2: Tuple[str, str]) -> bool:
    return p1[0] <= p2[1] and p2[0] <= p1[1]


def _extract_numeric_values(obj: Any) -> List[float]:
    """Recursively extracts finite numeric values from tool observation dicts/lists."""
    nums: List[float] = []
    if isinstance(obj, bool):
        return nums
    if isinstance(obj, (int, float)):
        nums.append(float(obj))
    elif isinstance(obj, dict):
        for v in obj.values():
            nums.extend(_extract_numeric_values(v))
    elif isinstance(obj, list):
        for item in obj:
            nums.extend(_extract_numeric_values(item))
    return nums


def extract_grounded_facts(
    observations: List[Dict[str, Any]],
    active_session_id: Optional[str] = None,
) -> Tuple[List[GroundedFact], Dict[str, Any]]:
    """Extracts typed, context-bound facts and deterministic derived metrics from tool observations."""
    facts: List[GroundedFact] = []
    known_entities: set[str] = set()
    cost_available_any = False
    cost_unavailable_seen = False

    period_buckets: Dict[Tuple[str, str, str, str, str], Dict[Tuple[str, str], Dict[str, Any]]] = {}
    all_period_recs: List[Dict[str, Any]] = []

    for obs in observations:
        if not isinstance(obs, dict):
            continue
        obs_session = obs.get("session_id")
        if active_session_id and obs_session and obs_session != active_session_id:
            continue

        obs_period = _parse_period_from_date_filter(obs.get("date_filter"))
        obs_curr = str(obs.get("currency") or "").upper() or None
        obs_fp = obs.get("dataset_fingerprint")

        rec = _extract_period_summary_record(obs)
        if rec is not None:
            all_period_recs.append(rec)
            if _is_bounded_period(rec["period"]):
                b_key = (
                    str(rec["session_id"] or ""),
                    str(rec["dataset_fingerprint"] or ""),
                    str(rec["currency"]),
                    str(rec["group_by"]),
                    str(rec["filters_key"]),
                )
                period_buckets.setdefault(b_key, {})[rec["period"]] = {"net_revenue": rec["net_revenue"]}  # type: ignore[index]

        # 1. summarize_sales top-level metrics + derived AOV
        if "net_revenue" in obs and isinstance(obs.get("net_revenue"), (int, float)):
            rev = float(obs["net_revenue"])
            facts.append(GroundedFact(rev, "revenue", "currency", None, obs_period, obs_session, metric_id="net_revenue", currency=obs_curr, dataset_fingerprint=obs_fp))
            orders = obs.get("total_orders")
            if isinstance(orders, (int, float)) and not isinstance(orders, bool) and orders > 0:
                aov = round(rev / float(orders), 2)
                facts.append(GroundedFact(aov, "aov", "currency", None, obs_period, obs_session, metric_id="aov", currency=obs_curr, dataset_fingerprint=obs_fp))
                facts.append(GroundedFact(float(orders), "count", "other", None, obs_period, obs_session, metric_id="total_orders", currency=obs_curr, dataset_fingerprint=obs_fp))
        if isinstance(obs.get("net_units"), (int, float)) and not isinstance(obs.get("net_units"), bool):
            facts.append(GroundedFact(float(obs["net_units"]), "count", "other", None, obs_period, obs_session, metric_id="net_units", currency=obs_curr, dataset_fingerprint=obs_fp))

        pm = obs.get("profit_metrics")
        if isinstance(pm, dict):
            if pm.get("available") is True:
                cost_available_any = True
            elif pm.get("available") is False:
                cost_unavailable_seen = True
            for k in ("gross_profit", "net_profit"):
                if isinstance(pm.get(k), (int, float)):
                    facts.append(GroundedFact(float(pm[k]), "profit", "currency", None, obs_period, obs_session, metric_id="gross_profit", currency=obs_curr, dataset_fingerprint=obs_fp))
            if isinstance(pm.get("gross_margin_percentage"), (int, float)):
                facts.append(GroundedFact(float(pm["gross_margin_percentage"]), "margin", "pct", None, obs_period, obs_session, metric_id="gross_margin_percentage", currency=obs_curr, dataset_fingerprint=obs_fp))

        # 2. returns_metrics (Phase 4.2 + unified metric_ids)
        rm = obs.get("returns_metrics")
        if isinstance(rm, dict):
            if isinstance(rm.get("returns_value"), (int, float)):
                facts.append(GroundedFact(float(rm["returns_value"]), "returns_value", "currency", None, obs_period, obs_session, metric_id="returns_value", currency=obs_curr, dataset_fingerprint=obs_fp))
            if isinstance(rm.get("gross_sales_before_returns"), (int, float)):
                facts.append(GroundedFact(float(rm["gross_sales_before_returns"]), "gross_sales", "currency", None, obs_period, obs_session, metric_id="gross_sales_before_returns", currency=obs_curr, dataset_fingerprint=obs_fp))
            if isinstance(rm.get("net_revenue_impact"), (int, float)):
                facts.append(GroundedFact(float(rm["net_revenue_impact"]), "returns_impact", "currency", None, obs_period, obs_session, metric_id="net_revenue_impact", currency=obs_curr, dataset_fingerprint=obs_fp))
                facts.append(GroundedFact(abs(float(rm["net_revenue_impact"])), "returns_impact", "currency", None, obs_period, obs_session, metric_id="net_revenue_impact", currency=obs_curr, dataset_fingerprint=obs_fp))
            if isinstance(rm.get("return_rate_percentage_of_gross_sales"), (int, float)):
                facts.append(GroundedFact(float(rm["return_rate_percentage_of_gross_sales"]), "returns_rate", "pct", None, obs_period, obs_session, metric_id="return_rate_percentage_of_gross_sales", currency=obs_curr, dataset_fingerprint=obs_fp))
            for c_key in ("returned_units", "return_rows_count", "affected_orders_count"):
                if isinstance(rm.get(c_key), (int, float)) and not isinstance(rm.get(c_key), bool):
                    facts.append(GroundedFact(float(rm[c_key]), "count", "other", None, obs_period, obs_session, metric_id=c_key, currency=obs_curr, dataset_fingerprint=obs_fp))

        # 3. groups (summarize_sales group_by)
        for g in obs.get("groups") or []:
            if isinstance(g, dict):
                ent = str(g["group_name"]).strip().lower() if g.get("group_name") else None
                if ent:
                    known_entities.add(ent)
                if isinstance(g.get("net_revenue"), (int, float)):
                    facts.append(GroundedFact(float(g["net_revenue"]), "revenue", "currency", ent, obs_period, obs_session))
                for k in ("gross_profit", "net_profit"):
                    if isinstance(g.get(k), (int, float)):
                        cost_available_any = True
                        facts.append(GroundedFact(float(g[k]), "profit", "currency", ent, obs_period, obs_session))
                if isinstance(g.get("gross_margin_percentage"), (int, float)):
                    facts.append(GroundedFact(float(g["gross_margin_percentage"]), "margin", "pct", ent, obs_period, obs_session))

        # 4. rankings (rank_products)
        for r in obs.get("rankings") or []:
            if isinstance(r, dict):
                ent = str(r["product"]).strip().lower() if r.get("product") else None
                if ent:
                    known_entities.add(ent)
                if isinstance(r.get("net_revenue"), (int, float)):
                    facts.append(GroundedFact(float(r["net_revenue"]), "revenue", "currency", ent, obs_period, obs_session))
                for k in ("gross_profit", "net_profit"):
                    if isinstance(r.get(k), (int, float)):
                        cost_available_any = True
                        facts.append(GroundedFact(float(r[k]), "profit", "currency", ent, obs_period, obs_session))
                if isinstance(r.get("gross_margin_percentage"), (int, float)):
                    facts.append(GroundedFact(float(r["gross_margin_percentage"]), "margin", "pct", ent, obs_period, obs_session))
                if isinstance(r.get("revenue_share_percentage"), (int, float)):
                    facts.append(GroundedFact(float(r["revenue_share_percentage"]), "share", "pct", ent, obs_period, obs_session))

        # 5. segments (segment_sales)
        if "profit_status" in obs:
            if obs.get("has_cost_data") is True:
                cost_available_any = True
            elif obs.get("has_cost_data") is False:
                cost_unavailable_seen = True

        segs = obs.get("segments") or []
        for seg in segs:
            if isinstance(seg, dict):
                ent = str(seg["name"]).strip().lower() if seg.get("name") else None
                if ent:
                    known_entities.add(ent)
                if isinstance(seg.get("net_revenue"), (int, float)):
                    s_rev = float(seg["net_revenue"])
                    facts.append(GroundedFact(s_rev, "revenue", "currency", ent, obs_period, obs_session))
                    s_ord = seg.get("net_orders")
                    if isinstance(s_ord, (int, float)) and not isinstance(s_ord, bool) and s_ord > 0:
                        facts.append(GroundedFact(round(s_rev / float(s_ord), 2), "aov", "currency", ent, obs_period, obs_session))
                for k in ("gross_profit", "net_profit"):
                    if isinstance(seg.get(k), (int, float)):
                        cost_available_any = True
                        facts.append(GroundedFact(float(seg[k]), "profit", "currency", ent, obs_period, obs_session))
                if isinstance(seg.get("gross_margin_percentage"), (int, float)):
                    facts.append(GroundedFact(float(seg["gross_margin_percentage"]), "margin", "pct", ent, obs_period, obs_session))
                if isinstance(seg.get("revenue_percentage"), (int, float)):
                    facts.append(GroundedFact(float(seg["revenue_percentage"]), "share", "pct", ent, obs_period, obs_session))
        if segs:
            seg_sum = sum(
                float(s["net_revenue"])
                for s in segs
                if isinstance(s, dict) and isinstance(s.get("net_revenue"), (int, float))
            )
            facts.append(GroundedFact(round(seg_sum, 2), "revenue", "currency", None, obs_period, obs_session))

        # 6. compare_periods
        pa_obj = obs.get("period_a")
        pb_obj = obs.get("period_b")
        pa_period = _parse_period_from_label(pa_obj.get("label")) if isinstance(pa_obj, dict) else None
        pb_period = _parse_period_from_label(pb_obj.get("label")) if isinstance(pb_obj, dict) else None
        cmp_pair = (pa_period, pb_period) if (pa_period and pb_period) else None

        for p_obj, p_per in ((pa_obj, pa_period), (pb_obj, pb_period)):
            if isinstance(p_obj, dict) and isinstance(p_obj.get("net_revenue"), (int, float)):
                p_rev = float(p_obj["net_revenue"])
                facts.append(GroundedFact(p_rev, "revenue", "currency", None, p_per, obs_session))
                p_ord = p_obj.get("orders_count")
                if isinstance(p_ord, (int, float)) and not isinstance(p_ord, bool) and p_ord > 0:
                    facts.append(GroundedFact(round(p_rev / float(p_ord), 2), "aov", "currency", None, p_per, obs_session))

        var = obs.get("variance")
        if isinstance(var, dict):
            if isinstance(var.get("revenue_delta"), (int, float)):
                d_val = float(var["revenue_delta"])
                facts.append(GroundedFact(d_val, "comparison_delta", "currency", None, None, obs_session, cmp_pair))
            if isinstance(var.get("revenue_growth_percentage"), (int, float)):
                g_val = float(var["revenue_growth_percentage"])
                facts.append(GroundedFact(g_val, "growth", "pct", None, None, obs_session, cmp_pair))
            if isinstance(var.get("units_growth_percentage"), (int, float)):
                ug_val = float(var["units_growth_percentage"])
                facts.append(GroundedFact(ug_val, "growth", "pct", None, None, obs_session, cmp_pair))

        # 7. analyze_data dynamic results
        if isinstance(obs.get("results"), list) and "row_count_matched" in obs:
            if obs.get("profit_status") == "UNAVAILABLE" or obs.get("has_cost_data") is False:
                cost_unavailable_seen = True
            group_cols_list = list(obs.get("group_by") or [])
            group_cols_set = set(group_cols_list)
            for row in obs.get("results") or []:
                if not isinstance(row, dict):
                    continue
                ent_parts = [str(row[gc]).strip().lower() for gc in group_cols_list if row.get(gc) is not None]
                ent = " | ".join(ent_parts) if ent_parts else None
                if ent:
                    known_entities.add(ent)
                row_rev_val: Optional[float] = None
                row_prof_val: Optional[float] = None
                has_explicit_margin = False
                for k, val in row.items():
                    if k in group_cols_set or isinstance(val, bool) or not isinstance(val, (int, float)):
                        continue
                    k_low = k.lower()
                    if "profit" in k_low:
                        cost_available_any = True
                        row_prof_val = float(val)
                        facts.append(GroundedFact(row_prof_val, "profit", "currency", ent, obs_period, obs_session))
                    elif "pct" in k_low or "margin" in k_low or "rate" in k_low:
                        has_explicit_margin = True
                        facts.append(GroundedFact(float(val), "margin", "pct", ent, obs_period, obs_session))
                    elif k_low == "rev" or k_low.endswith("_rev") or any(t in k_low for t in ("revenue", "price", "cost", "discount", "shipping", "tax", "amount", "sales")):
                        row_rev_val = float(val)
                        facts.append(GroundedFact(row_rev_val, "revenue", "currency", ent, obs_period, obs_session))
                    elif any(t in k_low for t in ("order", "unit", "quantity", "count", "rows")):
                        facts.append(GroundedFact(float(val), "count", "other", ent, obs_period, obs_session))
                    else:
                        facts.append(GroundedFact(float(val), "other", "currency", ent, obs_period, obs_session))
                if not has_explicit_margin and row_rev_val is not None and row_rev_val > 0 and row_prof_val is not None:
                    facts.append(
                        GroundedFact(round((row_prof_val / row_rev_val) * 100.0, 2), "margin", "pct", ent, obs_period, obs_session)
                    )
            pc = obs.get("period_comparison")
            if isinstance(pc, dict):
                for p_key in ("period_a", "period_b"):
                    p_obj = pc.get(p_key)
                    if isinstance(p_obj, dict):
                        p_per = _parse_period_from_label(p_obj.get("label"))
                        for row in p_obj.get("results") or []:
                            if isinstance(row, dict):
                                for k, val in row.items():
                                    if isinstance(val, (int, float)) and not isinstance(val, bool):
                                        facts.append(GroundedFact(float(val), "revenue", "currency", None, p_per, obs_session))

    # 8. Deterministic consecutive period-over-period growth across compatible summarize_sales calls
    for (b_sess, b_fp, b_curr, _, _), p_map in period_buckets.items():
        if len(p_map) < 2:
            continue
        ordered_periods = sorted(p_map.items(), key=lambda kv: (kv[0][0], kv[0][1]))
        for idx_p in range(len(ordered_periods) - 1):
            p_a, o_a = ordered_periods[idx_p]
            p_b, o_b = ordered_periods[idx_p + 1]
            # Only derive sequential growth for non-overlapping chronological periods
            if p_a[1] >= p_b[0]:
                continue
            rev_a = float(o_a["net_revenue"])
            rev_b = float(o_b["net_revenue"])
            delta = round(rev_b - rev_a, 2)
            facts.append(
                GroundedFact(
                    delta, "comparison_delta", "currency", None, None, b_sess or None, (p_a, p_b),
                    metric_id="revenue_delta", currency=b_curr, dataset_fingerprint=b_fp or None,
                )
            )
            if rev_a > 0:
                g_pct = round((delta / rev_a) * 100.0, 2)
                facts.append(
                    GroundedFact(
                        g_pct, "growth", "pct", None, None, b_sess or None, (p_a, p_b),
                        metric_id="revenue_growth_percentage", currency=b_curr, dataset_fingerprint=b_fp or None,
                    )
                )

    # 9. Deterministic subset-to-superset revenue share facts (isolated from growth & margin)
    for sh in _compute_subset_share_records(all_period_recs):
        if sh["share_pct"] is not None:
            nr = sh["num_rec"]
            facts.append(
                GroundedFact(
                    sh["share_pct"], "share", "pct", None, nr.get("period"), nr.get("session_id"), None,
                    metric_id="revenue_share_percentage", currency=sh["currency"], dataset_fingerprint=nr.get("dataset_fingerprint"),
                )
            )

    # Deduplicate identical GroundedFact entries cleanly while preserving order
    facts = list(dict.fromkeys(facts))

    meta = {
        "known_entities": known_entities,
        "cost_available": cost_available_any,
        "cost_explicitly_unavailable": cost_unavailable_seen and not cost_available_any,
        "has_period_scoped_facts": any(f.period is not None for f in facts),
        "currencies": {
            str(o.get("currency")).upper()
            for o in observations
            if isinstance(o, dict) and o.get("currency")
        } or {"USD"},
    }
    return facts, meta


def extract_metric_buckets(
    observations: List[Dict[str, Any]],
    active_session_id: Optional[str] = None,
) -> Dict[str, List[float]]:
    """Extracts typed numeric buckets (revenue, profit, margin, aov, returns, share, growth, all)."""
    facts, _ = extract_grounded_facts(observations, active_session_id=active_session_id)
    buckets: Dict[str, List[float]] = {
        "revenue": [],
        "profit": [],
        "margin": [],
        "aov": [],
        "returns": [],
        "share": [],
        "growth": [],
        "all": [],
    }
    for f in facts:
        buckets["all"].append(f.value)
        if f.metric_type == "revenue":
            buckets["revenue"].append(f.value)
        elif f.metric_type == "profit":
            buckets["profit"].append(f.value)
        elif f.metric_type == "margin":
            buckets["margin"].append(f.value)
        elif f.metric_type == "aov":
            buckets["aov"].append(f.value)
        elif f.metric_type in ("returns_value", "returns_impact", "returns_rate"):
            buckets["returns"].append(f.value)
        elif f.metric_type == "share":
            buckets["share"].append(f.value)
        elif f.metric_type == "growth":
            buckets["growth"].append(f.value)

    # Also keep raw observation numbers in 'all' for non-currency/non-pct legacy callers
    for obs in observations:
        if isinstance(obs, dict):
            obs_session = obs.get("session_id")
            if active_session_id and obs_session and obs_session != active_session_id:
                continue
            for v in _extract_numeric_values(obs):
                buckets["all"].append(v)

    return buckets


def _extract_currency_and_pct_tokens(text: str) -> Tuple[List[Tuple[str, float]], List[Tuple[str, float]]]:
    currency_matches = re.findall(
        r"(-?)\$\s*(-?[0-9][0-9,]*(?:\.[0-9]+)?)"
        r"|(-?)[€£]\s*(-?[0-9][0-9,]*(?:\.[0-9]+)?)"
        r"|(-?[0-9][0-9,]*(?:\.[0-9]+)?)\s*(?:USD|SAR|AED|YER|EUR|GBP|EGP|دولار|ريال(?:\s+سعودي|\s+يمني)?|ر\.س|درهم|د\.إ|يورو|جنيه)\b",
        text,
        flags=re.IGNORECASE,
    )
    pct_matches = re.findall(r"(-?[0-9][0-9,]*(?:\.[0-9]+)?)\s*%", text)
    currencies: List[Tuple[str, float]] = []
    pcts: List[Tuple[str, float]] = []
    for s1, g1, s2, g2, g3 in currency_matches:
        if g1:
            raw = f"{s1}{g1}" if s1 and not g1.startswith("-") else g1
            tok = f"${raw}"
        elif g2:
            raw = f"{s2}{g2}" if s2 and not g2.startswith("-") else g2
            tok = raw
        else:
            raw = g3
            tok = raw
        if raw:
            currencies.append((tok, float(raw.replace(",", ""))))
    for p in pct_matches:
        if p:
            pcts.append((f"{p}%", float(p.replace(",", ""))))
    return currencies, pcts


def _matches_any(val: float, candidates: List[float], tol: float = 0.15) -> bool:
    return any(abs(val - c) <= tol for c in candidates)


def _matches_facts(
    val: float,
    facts: List[GroundedFact],
    metric_types: Optional[Tuple[str, ...]] = None,
    kind: Optional[str] = None,
    entity: Optional[str] = None,
    periods: Optional[List[Tuple[str, str]]] = None,
    comparison_pair: Optional[Tuple[Tuple[str, str], Tuple[str, str]]] = None,
    tol: float = 0.15,
) -> bool:
    for f in facts:
        if metric_types and f.metric_type not in metric_types:
            continue
        if kind and f.kind != kind:
            continue
        if entity is not None and f.entity != entity:
            continue

        if f.comparison_periods is not None:
            if comparison_pair is not None:
                if not (
                    _periods_overlap(comparison_pair[0], f.comparison_periods[0])
                    and _periods_overlap(comparison_pair[1], f.comparison_periods[1])
                ):
                    continue
            elif periods:
                if not any(
                    _periods_overlap(p, f.comparison_periods[0]) or _periods_overlap(p, f.comparison_periods[1])
                    for p in periods
                ):
                    continue
        elif periods:
            if f.period is None:
                continue
            if not any(_periods_overlap(f.period, p) for p in periods):
                continue

        if abs(val - f.value) <= max(tol, get_metric_tolerance(f.metric_id, tol)):
            return True
    return False


def find_financial_contradictions(
    text: str,
    observations: List[Dict[str, Any]],
    active_session_id: Optional[str] = None,
) -> List[str]:
    """Checks text against tool observations for fabricated numbers or context-mismatched claims."""
    if not text or not isinstance(text, str):
        return []

    currencies, pcts = _extract_currency_and_pct_tokens(text)
    has_non_usd = bool(_NON_USD_CURRENCY_PATTERN.search(text))
    if not currencies and not pcts and not has_non_usd:
        return []

    # Allow pure refusal / limitation explanations that mention currency names (e.g. "cannot convert SAR to EUR")
    # ONLY when zero numeric currency or percentage claims appear in the text.
    if not currencies and not pcts:
        refusal_limitation_markers = (
            "cannot convert", "unable to convert", "cannot perform currency conversion",
            "unsupported", "not supported", "only supported", "not possible",
            "unavailable", "missing", "cannot calculate", "cannot compute",
            "لا يمكن تحويل", "لا يمكن التحويل", "غير مدعوم", "غير متوفر", "غير متوفرة", "فقط", "ناقص",
        )
        low_t = text.lower()
        if any(m in low_t for m in _UNAVAILABILITY_MARKERS) or any(m in low_t for m in refusal_limitation_markers):
            return []

    if not observations:
        tokens = [t for t, _ in currencies] + [t for t, _ in pcts]
        return [f"Unbacked financial figures without tool execution: {', '.join(tokens) or 'foreign currency'}"]

    facts, meta = extract_grounded_facts(observations, active_session_id=active_session_id)
    if not facts:
        tokens = [t for t, _ in currencies] + [t for t, _ in pcts]
        return [f"No matching session tool facts for figures: {', '.join(tokens) or 'foreign currency'}"]

    contradictions: List[str] = []

    currencies_in_obs = meta.get("currencies") or {"USD"}
    confirmed_currency = next(iter(currencies_in_obs)) if len(currencies_in_obs) == 1 else "USD"
    has_usd_token = bool(re.search(r"\$|\bUSD\b|دولار", text, flags=re.IGNORECASE))
    if confirmed_currency != "USD" and has_usd_token:
        contradictions.append(
            f"Unsupported currency referenced (dataset currency is {confirmed_currency} only, not USD)."
        )
    if has_non_usd:
        # Allow the single confirmed dataset currency (e.g. SAR/AED/YER) while blocking unconfirmed foreign currencies
        allowed_toks = CURRENCY_SYMBOLS.get(confirmed_currency, ())
        matched_non_usd = [m.group(0).lower() for m in _NON_USD_CURRENCY_PATTERN.finditer(text)]
        disallowed = [tok for tok in matched_non_usd if not any(a in tok for a in allowed_toks)]
        if confirmed_currency == "USD" or disallowed:
            contradictions.append(
                f"Unsupported currency referenced (dataset currency is {confirmed_currency} only)."
            )

    all_currency_vals = [f.value for f in facts if f.kind == "currency"]
    all_pct_vals = []
    for f in facts:
        if f.kind == "pct":
            all_pct_vals.append(f.value)
            if f.metric_type == "growth" and f.value < 0:
                # Allow unsigned percentage in global check; strict clause check enforces direction
                all_pct_vals.append(abs(f.value))
    inferred_default_year = _infer_unambiguous_year(observations)

    # 1. Global kind-aware presence check (prevents unit/order counts like 87 or 15 from passing as $87 or 15%)
    for tok, val in currencies:
        if not _matches_any(val, all_currency_vals):
            contradictions.append(f"Currency figure {tok} not found in grounded tool outputs")
    for tok, val in pcts:
        if not _matches_any(val, all_pct_vals):
            contradictions.append(f"Percentage figure {tok} not found in grounded tool outputs")

    # 2. Context-aware clause check (keep Markdown table rows intact so entity + cells bind together)
    clauses: List[str] = []
    for raw_line in text.splitlines():
        stripped_line = raw_line.strip()
        if not stripped_line:
            continue
        if "|" in stripped_line and stripped_line.startswith("|"):
            # Skip Markdown separator lines like |---|---|
            if re.fullmatch(r"[\|\s:\-]+", stripped_line):
                continue
            clauses.append(stripped_line)
        else:
            sub_clauses = re.split(
                r"(?:;|\||،|\(|\)|,\s*(?=(?:growing|increasing|decreasing|rose|fell|with\s+growth|with\s+a\s+growth|from\s+))|:(?=\s*[A-Za-z\u0600-\u06FF])|\.(?=\s|$)|\s+\band\b\s+|\s+و(?=(?:إجمالي|صافي|الربح|المبيعات|الإيرادات|هامش|متوسط|المرتجعات)))+",
                stripped_line,
            )
            clauses.extend(sub_clauses)
    known_entities: set[str] = meta["known_entities"]
    has_unavailability_disclaimer = any(m in text.lower() for m in _UNAVAILABILITY_MARKERS)

    for clause in clauses:
        cl = clause.lower().strip()
        if not cl:
            continue
        cl_curr, cl_pct = _extract_currency_and_pct_tokens(clause)
        if not cl_curr and not cl_pct:
            continue

        has_rev_kw = any(kw in cl for kw in _REVENUE_KEYWORDS)
        has_prof_kw = any(kw in cl for kw in _PROFIT_KEYWORDS)
        has_marg_kw = any(kw in cl for kw in _MARGIN_KEYWORDS)
        has_aov_kw = any(kw in cl for kw in _AOV_KEYWORDS)
        has_ret_kw = any(kw in cl for kw in _RETURNS_KEYWORDS)
        has_growth_kw = any(kw in cl for kw in _GROWTH_KEYWORDS)

        # Cost availability check
        if meta["cost_explicitly_unavailable"] and not has_unavailability_disclaimer:
            if (has_prof_kw and cl_curr) or (has_marg_kw and cl_pct):
                contradictions.append("Profit or margin figure claimed despite unavailable unit_cost data.")
                continue

        # Entity detection in clause (supports 1-3D compound entities; selects most specific unique match)
        matched_entities = [
            ent for ent in known_entities
            if all(part in cl for part in ent.split(" | "))
        ]
        if matched_entities:
            max_parts = max(len(e.split(" | ")) for e in matched_entities)
            most_specific = [e for e in matched_entities if len(e.split(" | ")) == max_parts]
            target_entity = most_specific[0] if len(most_specific) == 1 else None
        else:
            target_entity = None

        # Period & ordered comparison detection in clause
        clause_periods = _extract_periods_from_clause(clause, default_year=inferred_default_year)
        target_periods = clause_periods if (clause_periods and meta["has_period_scoped_facts"]) else None
        comparison_pair = _extract_ordered_comparison_pair(clause, clause_periods) if len(clause_periods) >= 2 else None

        # Determine allowed currency metric types for this clause
        allowed_curr_types: List[str] = []
        if has_aov_kw:
            allowed_curr_types.append("aov")
        if has_ret_kw:
            allowed_curr_types.extend(["returns_value", "returns_impact"])
            if "قبل المرتجع" in cl or "before return" in cl:
                allowed_curr_types.append("gross_sales")
        if has_rev_kw:
            allowed_curr_types.extend(["revenue", "gross_sales"])
        if has_prof_kw:
            allowed_curr_types.append("profit")
        if has_growth_kw or comparison_pair is not None:
            allowed_curr_types.append("comparison_delta")

        if allowed_curr_types and cl_curr:
            mtypes = tuple(dict.fromkeys(allowed_curr_types))
            for tok, val in cl_curr:
                if not _matches_facts(
                    val,
                    facts,
                    metric_types=mtypes,
                    kind="currency",
                    entity=target_entity,
                    periods=target_periods,
                    comparison_pair=comparison_pair,
                ):
                    contradictions.append(f"Claim {tok} does not match observed {mtypes} for this context.")

        # Generic period/entity binding when clause didn't match a specific keyword above
        elif (target_entity or target_periods) and cl_curr:
            for tok, val in cl_curr:
                if not _matches_facts(
                    val,
                    facts,
                    kind="currency",
                    entity=target_entity,
                    periods=target_periods,
                    comparison_pair=comparison_pair,
                ):
                    contradictions.append(f"Currency figure {tok} does not match the referenced entity/period context.")

        # Check Margin %, Returns Rate %, and Growth % binding
        if has_marg_kw and cl_pct and not has_growth_kw:
            pct_mtypes = ("margin", "returns_rate") if has_ret_kw else ("margin",)
            for tok, val in cl_pct:
                if not _matches_facts(
                    val, facts, metric_types=pct_mtypes, kind="pct", entity=target_entity, periods=target_periods
                ):
                    contradictions.append(f"Margin claim {tok} does not match observed {pct_mtypes} for this context.")
        elif has_ret_kw and cl_pct and not has_growth_kw:
            for tok, val in cl_pct:
                if not _matches_facts(
                    val, facts, metric_types=("returns_rate",), kind="pct", entity=target_entity, periods=target_periods
                ):
                    contradictions.append(f"Return rate claim {tok} does not match observed returns rate for this context.")
        elif has_growth_kw and cl_pct:
            has_inc_word = any(w in cl for w in _INCREASE_KEYWORDS) and not any(w in cl for w in _DECREASE_KEYWORDS)
            has_dec_word = any(w in cl for w in _DECREASE_KEYWORDS) and not any(w in cl for w in _INCREASE_KEYWORDS)
            allowed_growth_types = ["growth"]
            if has_ret_kw:
                allowed_growth_types.append("returns_rate")
            if has_marg_kw:
                allowed_growth_types.append("margin")
            g_mtypes = tuple(allowed_growth_types)
            for tok, val in cl_pct:
                matched_growth = _matches_facts(
                    val,
                    facts,
                    metric_types=("growth",),
                    kind="pct",
                    entity=target_entity,
                    periods=target_periods,
                    comparison_pair=comparison_pair,
                )
                matched_neg_decrease = (
                    val > 0
                    and has_dec_word
                    and _matches_facts(
                        -val,
                        facts,
                        metric_types=("growth",),
                        kind="pct",
                        entity=target_entity,
                        periods=target_periods,
                        comparison_pair=comparison_pair,
                    )
                )
                matched_other_allowed = len(g_mtypes) > 1 and _matches_facts(
                    val,
                    facts,
                    metric_types=tuple(t for t in g_mtypes if t != "growth"),
                    kind="pct",
                    entity=target_entity,
                    periods=target_periods,
                )
                if not (matched_growth or matched_neg_decrease or matched_other_allowed):
                    contradictions.append(f"Growth claim {tok} does not match observed {g_mtypes} for this comparison context.")
                elif matched_growth and not matched_other_allowed:
                    if val > 0 and has_dec_word:
                        contradictions.append(f"Growth direction mismatch: decrease wording used with positive growth {tok}.")
                    elif val < 0 and has_inc_word:
                        contradictions.append(f"Growth direction mismatch: increase wording used with negative growth {tok}.")
        elif (target_entity or target_periods) and cl_pct:
            for tok, val in cl_pct:
                if not _matches_facts(
                    val,
                    facts,
                    kind="pct",
                    entity=target_entity,
                    periods=target_periods,
                    comparison_pair=comparison_pair,
                ):
                    contradictions.append(f"Percentage figure {tok} does not match the referenced entity/period context.")

    return contradictions


def _format_verified_summary(observations: List[Dict[str, Any]], language: str) -> str:
    """Formats complete, currency-accurate verified metrics across all relevant tool observations."""
    # 1. Collect all single-period aggregate observations (summarize_sales + ungrouped analyze_data)
    period_recs = [r for o in observations if (r := _extract_period_summary_record(o)) is not None]
    if period_recs:
        ordered_items = _order_period_records(period_recs)
        period_lines: List[str] = []
        for _, rec in ordered_items:
            curr = rec["currency"]
            rev = rec["net_revenue"]
            units = rec["net_units"]
            orders = rec["total_orders"]
            gp = rec["gross_profit"]
            gm = rec["gross_margin_percentage"]
            rm = rec["returns_metrics"]
            s_rec = rec.get("sales_records")
            m_rec = rec.get("row_count_matched")

            rev_str = format_currency_value(float(rev), curr)
            gp_str = format_currency_value(float(gp), curr) if isinstance(gp, (int, float)) else ("غير متوفر (بيانات التكلفة ناقصة)" if language == "ar" else "UNAVAILABLE (missing unit_cost)")
            gm_str = f"{gm}%" if isinstance(gm, (int, float)) else ("غير متوفر" if language == "ar" else "UNAVAILABLE")

            ret_part = ""
            if rm:
                ret_rows = rm.get("return_rows_count", 0)
                ret_orders = rm.get("affected_orders_count")
                ret_units = rm.get("returned_units", 0)
                ret_val = rm.get("returns_value")
                ret_rate = rm.get("return_rate_percentage_of_gross_sales")
                ret_val_s = format_currency_value(float(ret_val), curr) if isinstance(ret_val, (int, float)) else str(ret_val)
                ret_rate_s = f"{ret_rate}%" if isinstance(ret_rate, (int, float)) else "-"
                if language == "ar":
                    ord_s = f" ({ret_orders} طلبًا متأثرًا)" if ret_orders is not None else ""
                    ret_part = f"، المرتجعات: {ret_rows} سطرًا{ord_s}، {ret_units} وحدة، قيمة {ret_val_s} ({ret_rate_s})"
                else:
                    ord_s = f" ({ret_orders} affected orders)" if ret_orders is not None else ""
                    ret_part = f", Returns: {ret_rows} rows{ord_s}, {ret_units} units, value {ret_val_s} ({ret_rate_s})"

            rec_part = ""
            if s_rec is not None or m_rec is not None:
                if language == "ar":
                    rec_part = f"، سجلات المبيعات {s_rec}" if s_rec is not None else ""
                    if m_rec is not None and m_rec != s_rec:
                        rec_part += f" (إجمالي المطابق {m_rec})"
                else:
                    rec_part = f", Sales Records {s_rec}" if s_rec is not None else ""
                    if m_rec is not None and m_rec != s_rec:
                        rec_part += f" (Total Matched {m_rec})"

            scope_lbl = _format_scope_label(rec, language)
            if language == "ar":
                period_lines.append(
                    f"- [{scope_lbl}] صافي المبيعات {rev_str}، إجمالي الربح {gp_str}، الهامش {gm_str}، "
                    f"صافي الوحدات {units}، الطلبات الفريدة {orders}{rec_part}{ret_part}."
                )
            else:
                period_lines.append(
                    f"- [{scope_lbl}] Net Revenue {rev_str}, Gross Profit {gp_str}, Gross Margin {gm_str}, "
                    f"Net Units {units}, Unique Orders {orders}{rec_part}{ret_part}."
                )

        # Append deterministic consecutive growth across compatible periods
        growth_lines: List[str] = []
        for gr in _compute_consecutive_period_growths(ordered_items):
            p_a, p_b, c_a, delta, g_pct = gr["p_a"], gr["p_b"], gr["currency"], gr["delta"], gr["growth_pct"]
            delta_s = format_currency_value(delta, c_a)
            if g_pct is not None:
                sign = "+" if g_pct > 0 else ""
                g_str = f"{sign}{g_pct}%"
            else:
                g_str = "UNDEFINED (zero/negative base)" if language == "en" else "غير معرّفة (أساس صفري/سالب)"
            if language == "ar":
                growth_lines.append(f"- التغير من ({p_a[0]}..{p_a[1]}) إلى ({p_b[0]}..{p_b[1]}): {delta_s} ({g_str})")
            else:
                growth_lines.append(f"- Change ({p_a[0]}..{p_a[1]}) → ({p_b[0]}..{p_b[1]}): {delta_s} ({g_str})")

        # Append deterministic subset-to-superset shares
        share_lines: List[str] = []
        for sh in _compute_subset_share_records(period_recs, language):
            sh_s = f"{sh['share_pct']}%" if sh["share_pct"] is not None else ("غير معرّفة" if language == "ar" else "UNDEFINED")
            if language == "ar":
                share_lines.append(f"- مساهمة [{sh['num_label']}] في [{sh['den_label']}]: {sh_s}")
            else:
                share_lines.append(f"- Share of [{sh['num_label']}] in [{sh['den_label']}]: {sh_s}")

        header = (
            "تم حجب الصياغة غير المطابقة، وهذه هي النتائج الموثقة من أدوات التحليل الفعلية:"
            if language == "ar"
            else "Unverified phrasing blocked. Verified tool metrics:"
        )
        all_lines = [header] + period_lines + growth_lines + share_lines
        return "\n".join(all_lines)
    for obs in reversed(observations):
        if isinstance(obs, dict) and "period_a" in obs and "period_b" in obs and "variance" in obs:
            curr = str(obs.get("currency") or "USD").upper()
            pa = obs["period_a"]
            pb = obs["period_b"]
            var = obs["variance"]
            g_pct = var.get("revenue_growth_percentage")
            g_str = f"{g_pct}%" if isinstance(g_pct, (int, float)) else str(var.get("revenue_growth_status"))
            pa_rev = format_currency_value(float(pa.get("net_revenue", 0)), curr)
            pb_rev = format_currency_value(float(pb.get("net_revenue", 0)), curr)
            delta_s = format_currency_value(float(var.get("revenue_delta", 0)), curr)
            if language == "ar":
                return (
                    f"تم حجب الصياغة غير المطابقة. مقارنة الفترات المعتمدة: "
                    f"{pa.get('label')} ({pa_rev}، {pa.get('net_units')} وحدة، {pa.get('orders_count')} طلبات) "
                    f"مقابل {pb.get('label')} ({pb_rev}، {pb.get('net_units')} وحدة، {pb.get('orders_count')} طلبات)، "
                    f"الفرق {delta_s}، النمو {g_str}."
                )
            return (
                f"Unverified phrasing blocked. Verified period comparison: "
                f"{pa.get('label')} ({pa_rev}, {pa.get('net_units')} units, {pa.get('orders_count')} orders) "
                f"vs {pb.get('label')} ({pb_rev}, {pb.get('net_units')} units, {pb.get('orders_count')} orders), "
                f"Delta {delta_s}, Growth {g_str}."
            )
    for obs in reversed(observations):
        if isinstance(obs, dict) and isinstance(obs.get("rankings"), list) and obs["rankings"]:
            curr = str(obs.get("currency") or "USD").upper()
            top = obs["rankings"][0]
            if isinstance(top, dict):
                prod = top.get("product", "Unknown")
                rev = top.get("net_revenue")
                gp = top.get("gross_profit")
                gm = top.get("gross_margin_percentage")
                rev_s = format_currency_value(float(rev), curr) if isinstance(rev, (int, float)) else str(rev)
                gp_s = format_currency_value(float(gp), curr) if isinstance(gp, (int, float)) else ("غير متوفر" if language == "ar" else "UNAVAILABLE")
                gm_s = f"{gm}%" if isinstance(gm, (int, float)) else ("غير متوفر" if language == "ar" else "UNAVAILABLE")
                if language == "ar":
                    return (
                        f"تم حجب الصياغة غير المطابقة. النتيجة المعتمدة للمنتج الأعلى ({prod}): "
                        f"صافي الإيرادات {rev_s}، إجمالي الربح {gp_s}، هامش الربح الإجمالي {gm_s}."
                    )
                return (
                    f"Unverified phrasing blocked. Verified top product ({prod}): "
                    f"Net Revenue {rev_s}, Gross Profit {gp_s}, Gross Margin {gm_s}."
                )
    for obs in reversed(observations):
        if isinstance(obs, dict) and isinstance(obs.get("segments"), list) and obs["segments"]:
            curr = str(obs.get("currency") or "USD").upper()
            parts = []
            for seg in obs["segments"][:5]:
                if isinstance(seg, dict):
                    name = seg.get("name", "Unknown")
                    rev = seg.get("net_revenue")
                    gp = seg.get("gross_profit")
                    gm = seg.get("gross_margin_percentage")
                    rev_s = format_currency_value(float(rev), curr) if isinstance(rev, (int, float)) else str(rev)
                    extra = f" (Profit {format_currency_value(float(gp), curr)}, Margin {gm}%)" if isinstance(gp, (int, float)) else ""
                    parts.append(f"{name}: {rev_s}{extra}")
            if parts:
                joined = " | ".join(parts)
                if language == "ar":
                    return f"تم حجب الصياغة غير المطابقة. ملخص الشرائح المعتمد: {joined}."
                return f"Unverified phrasing blocked. Verified segment metrics: {joined}."
    all_dyn_parts: List[str] = []
    for obs in observations:
        if isinstance(obs, dict) and isinstance(obs.get("results"), list) and obs["results"] and "row_count_matched" in obs:
            curr = str(obs.get("currency") or "USD").upper()
            group_cols = list(obs.get("group_by") or [])
            p_tup = _parse_period_from_date_filter(obs.get("date_filter"))
            p_tag = f"[{p_tup[0]}..{p_tup[1]}] " if p_tup else ""
            parts = []
            for row in obs["results"][:5]:
                if isinstance(row, dict):
                    lbl = " / ".join(str(row.get(gc, "-")) for gc in group_cols) if group_cols else ("الإجمالي" if language == "ar" else "Total")
                    metrics_s = []
                    for k, v in row.items():
                        if k in group_cols or v is None:
                            continue
                        if isinstance(v, float) and any(t in k.lower() for t in ("rev", "profit", "price", "cost", "amount")):
                            metrics_s.append(f"{k}={format_currency_value(v, curr)}")
                        elif "margin" in k.lower() or "pct" in k.lower():
                            metrics_s.append(f"{k}={v}%")
                        else:
                            metrics_s.append(f"{k}={v}")
                    parts.append(f"{p_tag}{lbl}: {', '.join(metrics_s)}")
            if parts:
                all_dyn_parts.append(" | ".join(parts))
    if all_dyn_parts:
        joined = "\n".join(f"- {p}" for p in all_dyn_parts)
        if language == "ar":
            return f"تم حجب الصياغة غير المطابقة. النتائج المعتمدة من التحليل الديناميكي:\n{joined}"
        return f"Unverified phrasing blocked. Verified dynamic analysis results:\n{joined}"
    if language == "ar":
        return "تم حجب الأرقام المالية غير المطابقة لنتائج أدوات التحليل المعتمدة."
    return "Unverified or contradictory financial figures were blocked."


def _classify_unbacked_sentence(
    sentence: str,
    missing_specs: List[Dict[str, Any]],
    has_unavailability_disclaimer: bool,
) -> Tuple[bool, List[Dict[str, Any]]]:
    """Determines whether a sentence makes an unbacked financial cost claim (vs a general recommendation)."""
    if has_unavailability_disclaimer:
        return False, []
    s_low = sentence.lower().strip()
    if not s_low:
        return False, []

    mentioned_specs = [s for s in missing_specs if any(kw in s_low for kw in s["text_keywords"])]
    if not mentioned_specs:
        return False, []

    has_number_or_currency = bool(re.search(r"(\$\s*\d|\d[\d,]*(?:\.\d+)?\s*(?:USD|%|دولار))", sentence, re.IGNORECASE))
    has_factual_claim = any(m in s_low for m in _FACTUAL_COST_CLAIM_MARKERS)
    is_recommendation = any(m in s_low for m in _RECOMMENDATION_MARKERS)

    # Allow general/conditional business recommendations that do NOT state fabricated cost figures
    if is_recommendation and not has_number_or_currency and not has_factual_claim:
        return False, []

    if has_number_or_currency or has_factual_claim:
        return True, mentioned_specs

    return False, []


def evaluate_and_ground_response(
    final_answer: str,
    user_query: str,
    dataset_columns: List[str],
    language: str = "en",
    tool_calls_history: Optional[List[Dict[str, Any]]] = None,
    active_session_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Programmatically enforces grounding and returns structured verification status.

    Returns:
        {
            "final_answer": str,
            "verification_status": "VERIFIED" | "PARTIAL" | "BLOCKED",
            "contradictions": List[str],
        }
    """
    if not final_answer or not isinstance(final_answer, str):
        return {"final_answer": final_answer, "verification_status": "VERIFIED", "contradictions": []}

    cols_lower = [str(c).strip().lower() for c in (dataset_columns or [])]
    answer_lower = final_answer.lower()
    query_lower = (user_query or "").lower()

    has_unavailability_disclaimer = any(m in answer_lower for m in _UNAVAILABILITY_MARKERS)

    missing_specs: List[Dict[str, Any]] = []
    for spec in _UNBACKED_CONCEPT_SPECS:
        col_exists = any(any(kw in col for kw in spec["col_keywords"]) for col in cols_lower)
        if not col_exists:
            missing_specs.append(spec)

    # 1. Check if user explicitly asked about an unbacked concept and model did not disclaim unavailability
    missing_queried = [
        spec for spec in missing_specs
        if any(kw in query_lower for kw in spec["text_keywords"]) and not has_unavailability_disclaimer
    ]

    # 2. Sentence-level unbacked cost claim check (preserves general recommendations & valid sentences)
    sentences = re.split(r"(?<=[.!؟\n])\s+", final_answer)
    kept_sentences: List[str] = []
    blocked_specs: List[Dict[str, Any]] = []
    for sent in sentences:
        is_unbacked, s_specs = _classify_unbacked_sentence(sent, missing_specs, has_unavailability_disclaimer)
        if is_unbacked:
            blocked_specs.extend(s_specs)
        else:
            kept_sentences.append(sent)

    if missing_queried:
        cols_display = ", ".join(dataset_columns) if dataset_columns else "none"
        if language == "ar":
            labels = "، ".join(s["ar_label"] for s in missing_queried)
            return {
                "final_answer": (
                    f"هذه البيانات غير متوفرة في ملف المبيعات المرفوع: ({labels}). "
                    f"الأعمدة المتوفرة فعلياً في البيانات هي: [{cols_display}]. "
                    "لا يمكن حساب أو استنتاج تكاليف أو أسباب غير موجودة في البيانات."
                ),
                "verification_status": "BLOCKED",
                "contradictions": ["Requested unbacked concept unavailable in dataset."],
            }
        labels = ", ".join(s["en_label"] for s in missing_queried)
        return {
            "final_answer": (
                f"The requested data ({labels}) is unavailable in the uploaded CSV dataset. "
                f"Available dataset columns are: [{cols_display}]. "
                "I cannot fabricate expenses, shipping costs, or unsupported causes."
            ),
            "verification_status": "BLOCKED",
            "contradictions": ["Requested unbacked concept unavailable in dataset."],
        }

    partial_blocked = False
    if blocked_specs:
        cols_display = ", ".join(dataset_columns) if dataset_columns else "none"
        if kept_sentences:
            partial_blocked = True
            # Partial isolation: keep verified sentences and append concise unavailability note
            unique_labels = list(dict.fromkeys(
                s["ar_label"] if language == "ar" else s["en_label"] for s in blocked_specs
            ))
            note = (
                f"ملاحظة: بيانات ({'، '.join(unique_labels)}) غير متوفرة في الملف المرفوع."
                if language == "ar"
                else f"Note: ({', '.join(unique_labels)}) data is unavailable in the uploaded CSV dataset."
            )
            final_answer = " ".join(kept_sentences).strip() + " " + note
        else:
            if language == "ar":
                labels = "، ".join(dict.fromkeys(s["ar_label"] for s in blocked_specs))
                return {
                    "final_answer": (
                        f"هذه البيانات غير متوفرة في ملف المبيعات المرفوع: ({labels}). "
                        f"الأعمدة المتوفرة فعلياً في البيانات هي: [{cols_display}]. "
                        "لا يمكن حساب أو استنتاج تكاليف أو أسباب غير موجودة في البيانات."
                    ),
                    "verification_status": "BLOCKED",
                    "contradictions": ["Unbacked cost claim blocked."],
                }
            labels = ", ".join(dict.fromkeys(s["en_label"] for s in blocked_specs))
            return {
                "final_answer": (
                    f"The requested data ({labels}) is unavailable in the uploaded CSV dataset. "
                    f"Available dataset columns are: [{cols_display}]. "
                    "I cannot fabricate expenses, shipping costs, or unsupported causes."
                ),
                "verification_status": "BLOCKED",
                "contradictions": ["Unbacked cost claim blocked."],
            }

    # Normalize Net Profit -> Gross Profit when no expense/shipping/tax columns exist
    has_opex_cols = any(
        any(kw in col for kw in spec["col_keywords"])
        for spec in _UNBACKED_CONCEPT_SPECS
        for col in cols_lower
    )
    if not has_opex_cols and not has_unavailability_disclaimer:
        final_answer = final_answer.replace("Net Profit", "Gross Profit").replace("net profit", "gross profit")
        final_answer = final_answer.replace("صافي الربح", "إجمالي الربح")

    # 3. Strict financial number & context-binding check against tool observations
    if tool_calls_history is not None:
        successful_obs = [
            tc.get("observation", {})
            for tc in tool_calls_history
            if tc.get("status") == "success" and isinstance(tc.get("observation"), dict)
        ]
        contradictions = find_financial_contradictions(
            final_answer, successful_obs, active_session_id=active_session_id
        )
        if contradictions:
            is_currency_conv_query = bool(
                re.search(
                    r"(?:convert|exchange\s*rate|into\s+(?:eur|usd|sar|yer|aed|gbp)|تحويل|حوّل|سعر\s*الصرف)",
                    query_lower,
                    flags=re.IGNORECASE,
                )
            )
            has_currency_contradiction = any("currency" in c.lower() for c in contradictions) or bool(
                _NON_USD_CURRENCY_PATTERN.search(final_answer) or re.search(r"\$|\bUSD\b|دولار", final_answer, flags=re.IGNORECASE)
            )
            if is_currency_conv_query and has_currency_contradiction and not successful_obs:
                if language == "ar":
                    return {
                        "final_answer": (
                            "تحويل العملات غير مدعوم. يدعم النظام العملة المعتمدة في الملف فقط "
                            "دون تحويل خارجي أو أسعار صرف."
                        ),
                        "verification_status": "BLOCKED",
                        "contradictions": contradictions,
                    }
                return {
                    "final_answer": (
                        "Currency conversion is not supported. Only the dataset's confirmed currency "
                        "is supported without external exchange-rate conversion."
                    ),
                    "verification_status": "BLOCKED",
                    "contradictions": contradictions,
                }
            return {
                "final_answer": _format_verified_summary(successful_obs, language),
                "verification_status": "BLOCKED",
                "contradictions": contradictions,
            }

    return {
        "final_answer": final_answer,
        "verification_status": "PARTIAL" if partial_blocked else "VERIFIED",
        "contradictions": [],
    }


def validate_and_ground_response(
    final_answer: str,
    user_query: str,
    dataset_columns: List[str],
    language: str = "en",
    tool_calls_history: Optional[List[Dict[str, Any]]] = None,
    active_session_id: Optional[str] = None,
) -> str:
    """Programmatically enforces grounding against dataset columns, context, and tool outputs."""
    return evaluate_and_ground_response(
        final_answer=final_answer,
        user_query=user_query,
        dataset_columns=dataset_columns,
        language=language,
        tool_calls_history=tool_calls_history,
        active_session_id=active_session_id,
    )["final_answer"]


_METRIC_HEADER_LABELS = {
    "net_revenue": ("صافي الإيرادات", "Net Revenue"),
    "revenue": ("الإيرادات", "Revenue"),
    "gross_profit": ("إجمالي الربح", "Gross Profit"),
    "net_profit": ("صافي الربح", "Net Profit"),
    "gross_margin_percentage": ("هامش الربح", "Gross Margin"),
    "net_units": ("صافي الوحدات", "Net Units"),
    "units": ("الوحدات", "Units"),
    "unique_orders": ("الطلبات الفريدة", "Unique Orders"),
    "total_orders": ("إجمالي الطلبات", "Total Orders"),
    "category": ("الفئة", "Category"),
    "product": ("المنتج", "Product"),
    "region": ("المنطقة", "Region"),
    "date": ("التاريخ", "Date"),
}


def render_grounded_data_blocks(observations: List[Dict[str, Any]], language: str = "ar") -> str:
    """Deterministically renders verified Markdown tables & metric blocks directly from tool observations."""
    if not observations:
        return ""
    is_ar = language == "ar"
    blocks: List[str] = []

    # 1. Unified single-period aggregates (summarize_sales + ungrouped analyze_data)
    period_recs: List[Dict[str, Any]] = []
    consumed_dyn_ids: set[int] = set()
    covered_periods: set[Tuple[str, str]] = set()
    for o in observations:
        rec = _extract_period_summary_record(o)
        if rec is not None:
            period_recs.append(rec)
            if rec["period"] and rec["period"][0] != "0000-01-01" and rec["period"][1] != "9999-12-31":
                covered_periods.add(rec["period"])
            if rec["source"] == "analyze_data":
                consumed_dyn_ids.add(id(o))

    if period_recs:
        ordered_items = _order_period_records(period_recs)
        has_records_col = any(
            rec.get("sales_records") is not None or rec.get("row_count_matched") is not None
            for _, rec in ordered_items
        )
        if has_records_col:
            hdr = (
                "| النطاق والفترة | صافي الإيرادات | إجمالي الربح | الهامش | الوحدات | الطلبات الفريدة | السجلات | المرتجعات |\n|---|---|---|---|---|---|---|---|"
                if is_ar
                else "| Scope & Period | Net Revenue | Gross Profit | Gross Margin | Net Units | Unique Orders | Records | Returns |\n|---|---|---|---|---|---|---|---|"
            )
        else:
            hdr = (
                "| الفترة | صافي الإيرادات | إجمالي الربح | الهامش | الوحدات | الطلبات الفريدة | المرتجعات |\n|---|---|---|---|---|---|---|"
                if is_ar
                else "| Period | Net Revenue | Gross Profit | Gross Margin | Net Units | Unique Orders | Returns |\n|---|---|---|---|---|---|---|"
            )
        rows_md = [hdr]
        for _, rec in ordered_items:
            curr = rec["currency"]
            p_lbl = _format_scope_label(rec, language)
            rev_s = format_currency_value(float(rec["net_revenue"]), curr)
            gp = rec["gross_profit"]
            gm = rec["gross_margin_percentage"]
            gp_s = format_currency_value(float(gp), curr) if isinstance(gp, (int, float)) else ("غير متوفر" if is_ar else "UNAVAILABLE")
            gm_s = f"{gm}%" if isinstance(gm, (int, float)) else ("غير متوفر" if is_ar else "UNAVAILABLE")
            rm = rec["returns_metrics"]
            if isinstance(rm, dict):
                r_rows = rm.get("return_rows_count", 0)
                rv_s = format_currency_value(float(rm.get("returns_value", 0)), curr)
                rr_s = f"{rm.get('return_rate_percentage_of_gross_sales', 0)}%"
                ret_s = f"{r_rows} ({rv_s} / {rr_s})" if r_rows == 0 else f"{rv_s} ({rr_s})"
            else:
                ret_s = "غير متوفر" if is_ar else "UNAVAILABLE"
            u_s = rec["net_units"] if rec["net_units"] is not None else ("غير متوفر" if is_ar else "UNAVAILABLE")
            o_s = rec["total_orders"] if rec["total_orders"] is not None else ("غير متوفر" if is_ar else "UNAVAILABLE")
            if has_records_col:
                s_rec = rec.get("sales_records")
                m_rec = rec.get("row_count_matched")
                if s_rec is not None and m_rec is not None and s_rec != m_rec:
                    rec_s = f"{s_rec} / {m_rec}"
                elif s_rec is not None:
                    rec_s = str(s_rec)
                elif m_rec is not None:
                    rec_s = str(m_rec)
                else:
                    rec_s = "-"
                rows_md.append(f"| {p_lbl} | {rev_s} | {gp_s} | {gm_s} | {u_s} | {o_s} | {rec_s} | {ret_s} |")
            else:
                rows_md.append(f"| {p_lbl} | {rev_s} | {gp_s} | {gm_s} | {u_s} | {o_s} | {ret_s} |")
        blocks.append("\n".join(rows_md))

        growth_rows = _compute_consecutive_period_growths(ordered_items)
        if growth_rows:
            g_rows: List[str] = []
            for gr in growth_rows:
                p_a, p_b, c_a, delta, g_pct = gr["p_a"], gr["p_b"], gr["currency"], gr["delta"], gr["growth_pct"]
                delta_s = format_currency_value(delta, c_a)
                if g_pct is not None:
                    g_s = f"{'+' if delta > 0 else ''}{g_pct}%"
                else:
                    g_s = "غير معرّفة" if is_ar else "UNDEFINED"
                g_rows.append(f"| {p_a[0]}..{p_a[1]} | {p_b[0]}..{p_b[1]} | {delta_s} | {g_s} |")
            g_hdr = (
                "| الفترة الأساسية | الفترة المقارنة | فرق الإيرادات | نسبة التغير |\n|---|---|---|---|"
                if is_ar
                else "| Baseline Period | Target Period | Revenue Delta | Change % |\n|---|---|---|---|"
            )
            blocks.append("\n".join([g_hdr] + g_rows))

        share_rows = _compute_subset_share_records(period_recs, language)
        if share_rows:
            sh_hdr = (
                "| النطاق الفرعي | الإجمالي المرجعي | إيراد النطاق الفرعي | الإيراد المرجعي | نسبة المساهمة |\n|---|---|---|---|---|"
                if is_ar
                else "| Subset Scope | Reference Total | Subset Revenue | Reference Revenue | Revenue Share |\n|---|---|---|---|---|"
            )
            sh_md = [sh_hdr]
            for sh in share_rows:
                sh_pct_s = f"{sh['share_pct']}%" if sh["share_pct"] is not None else ("غير معرّفة" if is_ar else "UNDEFINED")
                sh_md.append(
                    f"| {sh['num_label']} | {sh['den_label']} | "
                    f"{format_currency_value(sh['num_revenue'], sh['currency'])} | "
                    f"{format_currency_value(sh['den_revenue'], sh['currency'])} | {sh_pct_s} |"
                )
            blocks.append("\n".join(sh_md))

    # 2. compare_periods (skip if both periods are already rendered in the unified table above)
    for obs in observations:
        if isinstance(obs, dict) and "period_a" in obs and "period_b" in obs and "variance" in obs:
            curr = str(obs.get("currency") or "USD").upper()
            pa, pb, var = obs["period_a"], obs["period_b"], obs["variance"]
            pa_p = _parse_period_from_label(pa.get("label")) if isinstance(pa, dict) else None
            pb_p = _parse_period_from_label(pb.get("label")) if isinstance(pb, dict) else None
            if pa_p and pb_p and pa_p in covered_periods and pb_p in covered_periods:
                continue
            g_pct = var.get("revenue_growth_percentage")
            g_s = f"{g_pct}%" if isinstance(g_pct, (int, float)) else str(var.get("revenue_growth_status"))
            hdr = (
                "| الفترة | صافي الإيرادات | الوحدات | الطلبات | الفرق | النمو |\n|---|---|---|---|---|---|"
                if is_ar
                else "| Period | Net Revenue | Units | Orders | Delta | Growth |\n|---|---|---|---|---|---|"
            )
            r1 = f"| {pa.get('label')} | {format_currency_value(float(pa.get('net_revenue', 0)), curr)} | {pa.get('net_units')} | {pa.get('orders_count')} | - | - |"
            r2 = f"| {pb.get('label')} | {format_currency_value(float(pb.get('net_revenue', 0)), curr)} | {pb.get('net_units')} | {pb.get('orders_count')} | {format_currency_value(float(var.get('revenue_delta', 0)), curr)} | {g_s} |"
            blocks.append("\n".join([hdr, r1, r2]))

    # 3. segment_sales
    for obs in observations:
        if isinstance(obs, dict) and isinstance(obs.get("segments"), list) and obs["segments"]:
            curr = str(obs.get("currency") or "USD").upper()
            hdr = (
                f"| {obs.get('dimension', 'الشريحة')} | الطلبات | الوحدات | صافي الإيرادات | إجمالي الربح | الهامش | الحصة |\n|---|---|---|---|---|---|---|"
                if is_ar
                else f"| {obs.get('dimension', 'Segment')} | Orders | Units | Net Revenue | Gross Profit | Margin | Share |\n|---|---|---|---|---|---|---|"
            )
            seg_rows = [hdr]
            for seg in obs["segments"][:15]:
                if isinstance(seg, dict):
                    gp = seg.get("gross_profit")
                    gm = seg.get("gross_margin_percentage")
                    gp_s = format_currency_value(float(gp), curr) if isinstance(gp, (int, float)) else ("غير متوفر" if is_ar else "UNAVAILABLE")
                    gm_s = f"{gm}%" if isinstance(gm, (int, float)) else ("غير متوفر" if is_ar else "UNAVAILABLE")
                    seg_rows.append(
                        f"| {seg.get('name')} | {seg.get('net_orders')} | {seg.get('net_units')} | "
                        f"{format_currency_value(float(seg.get('net_revenue', 0)), curr)} | {gp_s} | {gm_s} | {seg.get('revenue_percentage')}% |"
                    )
            blocks.append("\n".join(seg_rows))

    # 4. rank_products
    for obs in observations:
        if isinstance(obs, dict) and isinstance(obs.get("rankings"), list) and obs["rankings"]:
            curr = str(obs.get("currency") or "USD").upper()
            hdr = (
                "| المنتج | الوحدات | صافي الإيرادات | إجمالي الربح | الهامش |\n|---|---|---|---|---|"
                if is_ar
                else "| Product | Units | Net Revenue | Gross Profit | Margin |\n|---|---|---|---|---|"
            )
            r_rows = [hdr]
            for r in obs["rankings"][:15]:
                if isinstance(r, dict):
                    gp = r.get("gross_profit")
                    gm = r.get("gross_margin_percentage")
                    gp_s = format_currency_value(float(gp), curr) if isinstance(gp, (int, float)) else ("غير متوفر" if is_ar else "UNAVAILABLE")
                    gm_s = f"{gm}%" if isinstance(gm, (int, float)) else ("غير متوفر" if is_ar else "UNAVAILABLE")
                    r_rows.append(
                        f"| {r.get('product')} | {r.get('units')} | {format_currency_value(float(r.get('net_revenue', 0)), curr)} | {gp_s} | {gm_s} |"
                    )
            blocks.append("\n".join(r_rows))

    # 5. analyze_data (grouped or multi-row results not already rendered in #1)
    for obs in observations:
        if id(obs) in consumed_dyn_ids:
            continue
        if isinstance(obs, dict) and isinstance(obs.get("results"), list) and obs["results"] and "row_count_matched" in obs:
            if obs.get("truncated") and period_recs:
                continue
            curr = str(obs.get("currency") or "USD").upper()
            cols = list(obs["results"][0].keys())
            lbls = [_METRIC_HEADER_LABELS.get(str(c), (str(c), str(c)))[0 if is_ar else 1] for c in cols]
            hdr = "| " + " | ".join(lbls) + " |\n|" + "|".join("---" for _ in cols) + "|"
            a_rows = [hdr]
            for row in obs["results"][:20]:
                if isinstance(row, dict):
                    cells = []
                    for c in cols:
                        v = row.get(c)
                        if v is None:
                            cells.append("غير متوفر" if is_ar else "UNAVAILABLE")
                        elif isinstance(v, (int, float)) and not isinstance(v, bool) and any(t in str(c).lower() for t in ("rev", "profit", "price", "cost", "amount")):
                            cells.append(format_currency_value(float(v), curr))
                        elif isinstance(v, (int, float)) and not isinstance(v, bool) and any(t in str(c).lower() for t in ("margin", "pct", "rate")):
                            cells.append(f"{v}%")
                        else:
                            cells.append(str(v))
                    a_rows.append("| " + " | ".join(cells) + " |")
            if obs.get("truncated"):
                note_t = f"\n*ملاحظة: النتائج المعروضة مقتطعة ({len(obs['results'])} من {obs.get('total_groups')}).*" if is_ar else f"\n*Note: Results truncated ({len(obs['results'])} of {obs.get('total_groups')}).*"
                blocks.append("\n".join(a_rows) + note_t)
            else:
                blocks.append("\n".join(a_rows))

    # 6. detect_anomalies
    for obs in observations:
        if isinstance(obs, dict) and "anomalies_count" in obs:
            cnt = obs.get("anomalies_count", 0)
            mth = obs.get("method_used", "-")
            blocks.append(
                f"- {'القيم الشاذة المرصودة' if is_ar else 'Detected Anomalies'}: **{cnt}** ({mth})"
            )

    seen_blocks: set[str] = set()
    unique_blocks: List[str] = []
    for b in blocks:
        b_norm = b.strip()
        if b_norm and b_norm not in seen_blocks:
            seen_blocks.add(b_norm)
            unique_blocks.append(b_norm)
    return "\n\n".join(unique_blocks)


def _check_qualitative_ranking_consistency(
    clause: str,
    observations: List[Dict[str, Any]],
    default_year: Optional[int],
) -> Optional[str]:
    """Detects false superlative claims (e.g. claiming a non-top period/entity is best/highest by revenue)."""
    cl = (clause or "").lower()
    is_best_rev_claim = any(
        w in cl for w in ("أفضل شهر", "الأعلى إيراد", "الأعلى مبيع", "أعلى شهر", "best month", "highest revenue", "top month", "top revenue")
    )
    if not is_best_rev_claim:
        return None

    # Check multi-period winner across summarize_sales & ungrouped analyze_data
    sum_periods: List[Tuple[Tuple[str, str], float]] = []
    for obs in observations:
        rec = _extract_period_summary_record(obs)
        if rec is not None and rec["period"] and rec["period"][0] != "0000-01-01" and rec["period"][1] != "9999-12-31":
            sum_periods.append((rec["period"], float(rec["net_revenue"])))
    if len(sum_periods) >= 2:
        max_rev = max(r for _, r in sum_periods)
        winners = [p for p, r in sum_periods if abs(r - max_rev) <= 0.05]
        mentioned = _extract_periods_from_clause(clause, default_year=default_year)
        if len(mentioned) == 1 and not any(_periods_overlap(mentioned[0], w) for w in winners):
            return f"Qualitative ranking mismatch: claimed period {mentioned[0]} is not the highest-revenue period ({winners[0]})."
    return None


_CAUSAL_CONNECTOR_RE = re.compile(
    r"(?:بسبب|يعود إلى|يرجع إلى|نتيجة لـ?|مدفوعًا بـ?|مدفوعة بـ?|ناجم عن|because of|due to|driven by|caused by|attributed to|owing to)\s+(.+)",
    re.IGNORECASE,
)
_GROUNDED_CAUSE_TERMS = (
    "revenue", "sales", "profit", "margin", "unit", "units", "order", "orders", "return", "returns", "aov", "volume", "price", "cost",
    "إيراد", "مبيع", "ربح", "هامش", "وحدة", "وحدات", "طلب", "طلبات", "مرتجع", "سعر", "تكلفة", "حجم", "كمية",
)


def _check_unsupported_causal_claim(
    clause: str,
    observations: List[Dict[str, Any]],
) -> Optional[str]:
    """Rejects causal explanations that invoke external/unobserved factors not present in tool outputs."""
    m = _CAUSAL_CONNECTOR_RE.search(clause or "")
    if not m:
        return None
    tail = m.group(1).strip().lower()
    if any(term in tail for term in _GROUNDED_CAUSE_TERMS):
        return None
    # Allow if tail names an actual observed entity (product/category/region/segment) from tool outputs
    for obs in observations or []:
        if not isinstance(obs, dict):
            continue
        for lst_key in ("rankings", "segments", "groups", "results"):
            for item in obs.get(lst_key) or []:
                if isinstance(item, dict):
                    for val in item.values():
                        if isinstance(val, str) and len(val.strip()) >= 2 and val.strip().lower() in tail:
                            return None
    return "Unsupported causal claim: causal explanation is not backed by tool observations."


def _strip_markdown_tables(text: str) -> str:
    """Removes Markdown table blocks from model narrative when deterministic tables are rendered."""
    if not text:
        return ""
    lines = text.splitlines()
    out: List[str] = []
    i = 0
    while i < len(lines):
        ln = lines[i].strip()
        if ln.startswith("|") and i + 1 < len(lines) and re.match(r"^\|[\s:\-\|]+\|$", lines[i + 1].strip()):
            i += 2
            while i < len(lines) and lines[i].strip().startswith("|"):
                i += 1
            continue
        out.append(lines[i])
        i += 1
    return re.sub(r"\n{3,}", "\n\n", "\n".join(out)).strip()


def _strip_embedded_json_blocks(text: str) -> str:
    """Removes fenced JSON blocks and raw/broken JSON object fragments from model narrative."""
    if not text:
        return ""
    cleaned = re.sub(r"```(?:json)?\s*\{[\s\S]*?(?:```|$)", "", text, flags=re.IGNORECASE)
    decoder = json.JSONDecoder()
    idx = 0
    parts: List[str] = []
    n = len(cleaned)
    while idx < n:
        pos = cleaned.find("{", idx)
        if pos == -1:
            parts.append(cleaned[idx:])
            break
        parts.append(cleaned[idx:pos])
        try:
            obj, end_pos = decoder.raw_decode(cleaned, pos)
            if isinstance(obj, dict) and any(k in obj for k in ("summary", "insights", "recommendations")):
                idx = end_pos
                continue
        except Exception:
            if any(k in cleaned[pos:] for k in ('"summary"', '"insights"', '"recommendations"')):
                break
        parts.append("{")
        idx = pos + 1
    return re.sub(r"\n{3,}", "\n\n", "".join(parts)).strip()


def _check_unsupported_generalization(
    clause: str,
    observations: List[Dict[str, Any]],
) -> Optional[str]:
    """Rejects absolute all-metrics generalizations when observed metrics moved in mixed directions."""
    cl = (clause or "").lower()
    is_all_metrics_claim = any(
        w in cl
        for w in (
            "كافة المؤشرات",
            "جميع المؤشرات",
            "كل المؤشرات",
            "بلا استثناء",
            "all metrics",
            "every metric",
            "across all indicators",
            "without exception",
        )
    )
    if not is_all_metrics_claim:
        return None
    recs = [r for o in (observations or []) if (r := _extract_period_summary_record(o)) is not None and r["period"] is not None]
    recs.sort(key=lambda r: r["period"])
    if len(recs) >= 2:
        prev_r, curr_r = recs[-2], recs[-1]
        rev_dir = curr_r["net_revenue"] - prev_r["net_revenue"]
        gm_prev, gm_curr = prev_r.get("gross_margin_percentage"), curr_r.get("gross_margin_percentage")
        if isinstance(gm_prev, (int, float)) and isinstance(gm_curr, (int, float)):
            gm_dir = gm_curr - gm_prev
            if (rev_dir < 0 and gm_dir > 0) or (rev_dir > 0 and gm_dir < 0):
                return "Unsupported generalization: not all observed metrics moved in the claimed direction."
    return None


_TECH_TOKEN_REPLACEMENTS = (
    (re.compile(r"\(\s*unit_cost\s*\)", re.IGNORECASE), ""),
    (re.compile(r"\bunit_cost\b", re.IGNORECASE), ("تكلفة الوحدة", "unit cost")),
    (re.compile(r"\bunit_price\b", re.IGNORECASE), ("سعر الوحدة", "unit price")),
    (re.compile(r"\bnet_revenue\b", re.IGNORECASE), ("صافي الإيرادات", "net revenue")),
    (re.compile(r"\bgross_profit\b", re.IGNORECASE), ("إجمالي الربح", "gross profit")),
    (re.compile(r"\bgross_margin_percentage\b", re.IGNORECASE), ("هامش الربح", "gross margin")),
    (re.compile(r"\border_id\b", re.IGNORECASE), ("رقم الطلب", "order ID")),
    (re.compile(r"\(\s*(?:summarize_sales|analyze_data|compare_periods|segment_sales|rank_products|detect_anomalies|inspect_dataset|validate_dataset|generate_report)\s*\)", re.IGNORECASE), ""),
    (re.compile(r"\b(?:summarize_sales|analyze_data|compare_periods|segment_sales|rank_products|detect_anomalies|inspect_dataset|validate_dataset|generate_report)\b", re.IGNORECASE), ""),
)


def _sanitize_technical_tokens(text: str, language: str) -> str:
    """Replaces internal column/tool identifiers with merchant-friendly labels."""
    if not text:
        return ""
    is_ar = language == "ar"
    out = text
    for pattern, repl in _TECH_TOKEN_REPLACEMENTS:
        rep_str = repl[0 if is_ar else 1] if isinstance(repl, tuple) else repl
        out = pattern.sub(rep_str, out)
    return re.sub(r"\s{2,}", " ", out).strip()


def _parse_structured_json_response(raw_text: str) -> Optional[Dict[str, Any]]:
    """Attempts to parse a structured JSON final response (direct, fenced, or embedded in prose)."""
    if not raw_text or not isinstance(raw_text, str):
        return None
    cleaned = raw_text.strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned, flags=re.IGNORECASE)
        cleaned = re.sub(r"\s*```$", "", cleaned)
    if cleaned.startswith("{"):
        try:
            parsed = json.loads(cleaned)
            if isinstance(parsed, dict) and any(k in parsed for k in ("summary", "insights", "recommendations")):
                return parsed
        except Exception:
            pass

    for m in re.finditer(r"```(?:json)?\s*(\{[\s\S]*?\})\s*```", raw_text, flags=re.IGNORECASE):
        try:
            parsed = json.loads(m.group(1))
            if isinstance(parsed, dict) and any(k in parsed for k in ("summary", "insights", "recommendations")):
                return parsed
        except Exception:
            continue

    decoder = json.JSONDecoder()
    pos = 0
    while True:
        pos = raw_text.find("{", pos)
        if pos == -1:
            break
        try:
            parsed, _ = decoder.raw_decode(raw_text, pos)
            if isinstance(parsed, dict) and any(k in parsed for k in ("summary", "insights", "recommendations")):
                return parsed
        except Exception:
            pass
        pos += 1
    return None


def compose_structured_grounded_response(
    raw_final_answer: str,
    user_query: str,
    dataset_columns: List[str],
    language: str = "en",
    tool_calls_history: Optional[List[Dict[str, Any]]] = None,
    active_session_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Composes mandatory deterministic evidence blocks with validated model interpretation.

    - Whenever verified tool observations exist, data tables & metrics are ALWAYS rendered
      deterministically from tool outputs regardless of whether Gemini returned valid JSON,
      malformed JSON, or legacy plain text.
    - Narrative claims (JSON items or plain text) are validated individually; invalid claims are
      isolated/excluded as PARTIAL without losing verified data.
    """
    successful_obs = [
        tc.get("observation", {})
        for tc in (tool_calls_history or [])
        if tc.get("status") == "success" and isinstance(tc.get("observation"), dict)
    ]

    if not successful_obs:
        return evaluate_and_ground_response(
            final_answer=raw_final_answer,
            user_query=user_query,
            dataset_columns=dataset_columns,
            language=language,
            tool_calls_history=tool_calls_history,
            active_session_id=active_session_id,
        )

    is_ar = language == "ar"
    data_md = render_grounded_data_blocks(successful_obs, language=language)
    default_yr = _infer_unambiguous_year(successful_obs)
    structured = _parse_structured_json_response(raw_final_answer)

    kept_summary: List[str] = []
    kept_insights: List[str] = []
    kept_recs: List[str] = []
    seen_narrative: set[str] = set()
    all_contradictions: List[str] = []

    def _add_unique(target_list: List[str], text_val: str, prefix: str = "") -> None:
        norm = re.sub(r"\s+", " ", text_val.strip()).lower()
        if norm and norm not in seen_narrative:
            seen_narrative.add(norm)
            target_list.append(f"{prefix}{text_val.strip()}")

    if structured is not None:
        narrative_items: List[Tuple[str, str]] = []
        if isinstance(structured.get("summary"), str) and structured["summary"].strip():
            narrative_items.append(("summary", _strip_markdown_tables(structured["summary"].strip())))
        for item in structured.get("insights") or []:
            txt = item.get("text") if isinstance(item, dict) else str(item)
            if txt and txt.strip():
                narrative_items.append(("insight", _strip_markdown_tables(txt.strip())))
        for item in structured.get("recommendations") or []:
            txt = item.get("text") if isinstance(item, dict) else str(item)
            if txt and txt.strip():
                narrative_items.append(("recommendation", _strip_markdown_tables(txt.strip())))

        for kind_k, text_item in narrative_items:
            if not text_item:
                continue
            eval_item = evaluate_and_ground_response(
                final_answer=text_item,
                user_query=user_query,
                dataset_columns=dataset_columns,
                language=language,
                tool_calls_history=tool_calls_history,
                active_session_id=active_session_id,
            )
            qual_err = _check_qualitative_ranking_consistency(text_item, successful_obs, default_yr)
            causal_err = _check_unsupported_causal_claim(text_item, successful_obs) if kind_k != "recommendation" else None
            gen_err = _check_unsupported_generalization(text_item, successful_obs) if kind_k != "recommendation" else None
            if eval_item["verification_status"] != "VERIFIED" or qual_err or causal_err or gen_err:
                all_contradictions.extend(eval_item.get("contradictions") or [])
                if qual_err:
                    all_contradictions.append(qual_err)
                if causal_err:
                    all_contradictions.append(causal_err)
                if gen_err:
                    all_contradictions.append(gen_err)
                continue
            clean_txt = _sanitize_technical_tokens(eval_item["final_answer"], language)
            if kind_k == "summary":
                _add_unique(kept_summary, clean_txt)
            elif kind_k == "insight":
                _add_unique(kept_insights, clean_txt, prefix="- ")
            else:
                _add_unique(kept_recs, clean_txt, prefix="- ")
    else:
        stripped_text = _strip_embedded_json_blocks(raw_final_answer or "")
        if data_md:
            stripped_text = _strip_markdown_tables(stripped_text)
        raw_stripped = (raw_final_answer or "").strip()
        looks_like_broken_json = raw_stripped.startswith("{") or raw_stripped.startswith("```")
        if looks_like_broken_json and not stripped_text:
            all_contradictions.append("Malformed structured JSON narrative excluded.")
        elif stripped_text:
            if len(stripped_text) < len(raw_stripped) and any(k in raw_stripped for k in ('"summary"', '"insights"', '"recommendations"')):
                all_contradictions.append("Malformed structured JSON fragment excluded.")
            eval_plain = evaluate_and_ground_response(
                final_answer=stripped_text,
                user_query=user_query,
                dataset_columns=dataset_columns,
                language=language,
                tool_calls_history=tool_calls_history,
                active_session_id=active_session_id,
            )
            qual_err = _check_qualitative_ranking_consistency(stripped_text, successful_obs, default_yr)
            causal_err = _check_unsupported_causal_claim(stripped_text, successful_obs)
            gen_err = _check_unsupported_generalization(stripped_text, successful_obs)
            if eval_plain["verification_status"] != "VERIFIED" or qual_err or causal_err or gen_err:
                all_contradictions.extend(eval_plain.get("contradictions") or [])
                if qual_err:
                    all_contradictions.append(qual_err)
                if causal_err:
                    all_contradictions.append(causal_err)
                if gen_err:
                    all_contradictions.append(gen_err)
            elif eval_plain["final_answer"].strip():
                _add_unique(kept_summary, _sanitize_technical_tokens(eval_plain["final_answer"].strip(), language))

    sections: List[str] = []
    if kept_summary:
        sections.append("\n".join(kept_summary))
    if data_md:
        sections.append(data_md)
    if kept_insights:
        hdr_i = "### أبرز الاستنتاجات" if is_ar else "### Key Insights"
        sections.append(hdr_i + "\n" + "\n".join(kept_insights))
    if kept_recs:
        hdr_r = "### التوصيات" if is_ar else "### Recommendations"
        sections.append(hdr_r + "\n" + "\n".join(kept_recs))

    if all_contradictions:
        note = (
            "> *ملاحظة: تم عرض النتائج الموثقة أعلاه وعزل استنتاجات غير متطابقة مع الأدلة المعتمدة.*"
            if is_ar
            else "> *Note: Verified tool results are shown above; unverified narrative claims were excluded.*"
        )
        sections.append(note)
        status = "PARTIAL" if data_md else "BLOCKED"
    else:
        status = "VERIFIED"

    final_composed = "\n\n".join(s for s in sections if s.strip())
    if not final_composed:
        final_composed = _format_verified_summary(successful_obs, language)
        status = "BLOCKED"

    return {
        "final_answer": final_composed,
        "verification_status": status,
        "contradictions": all_contradictions,
    }
