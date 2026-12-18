"""RetailMind AI — Deterministic Financial Grounding & Metric-Binding Validator.

Prevents LLMs and reports from displaying fabricated financial figures,
metric-swapped values (e.g., reporting Gross Profit as Revenue or vice versa),
or unbacked expense/shipping claims.
"""

import re
from typing import Any, Dict, List, Optional, Tuple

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
        "text_keywords": ("tax", "taxes", "vat", "ضريبة", "ضرائب"),
    },
    {
        "key": "marketing",
        "en_label": "marketing/advertising spend",
        "ar_label": "تكاليف التسويق أو الإعلانات",
        "col_keywords": ("marketing", "ad_spend", "ads", "تسويق", "اعلان"),
        "text_keywords": ("marketing cost", "ad spend", "advertising", "تكاليف التسويق", "الإعلانات"),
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

_REVENUE_KEYWORDS = ("revenue", "sales", "المبيعات", "الإيرادات", "إيرادات", "مبيعات")
_PROFIT_KEYWORDS = ("gross profit", "net profit", "profit", "إجمالي الربح", "صافي الربح", "الربح", "أرباح", "ربح")
_MARGIN_KEYWORDS = ("margin", "هامش")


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


def extract_metric_buckets(observations: List[Dict[str, Any]]) -> Dict[str, List[float]]:
    """Extracts typed numeric buckets (revenue, profit, margin, all) from tool observations."""
    buckets: Dict[str, List[float]] = {
        "revenue": [],
        "profit": [],
        "margin": [],
        "all": [],
    }
    for obs in observations:
        if not isinstance(obs, dict):
            continue
        buckets["all"].extend(_extract_numeric_values(obs))

        if isinstance(obs.get("net_revenue"), (int, float)):
            buckets["revenue"].append(float(obs["net_revenue"]))

        pm = obs.get("profit_metrics")
        if isinstance(pm, dict):
            for k in ("gross_profit", "net_profit"):
                if isinstance(pm.get(k), (int, float)):
                    buckets["profit"].append(float(pm[k]))
            if isinstance(pm.get("gross_margin_percentage"), (int, float)):
                buckets["margin"].append(float(pm["gross_margin_percentage"]))

        for g in obs.get("groups") or []:
            if isinstance(g, dict):
                if isinstance(g.get("net_revenue"), (int, float)):
                    buckets["revenue"].append(float(g["net_revenue"]))
                for k in ("gross_profit", "net_profit"):
                    if isinstance(g.get(k), (int, float)):
                        buckets["profit"].append(float(g[k]))

        for r in obs.get("rankings") or []:
            if isinstance(r, dict):
                if isinstance(r.get("net_revenue"), (int, float)):
                    buckets["revenue"].append(float(r["net_revenue"]))
                for k in ("gross_profit", "net_profit"):
                    if isinstance(r.get(k), (int, float)):
                        buckets["profit"].append(float(r[k]))

        for seg in obs.get("segments") or []:
            if isinstance(seg, dict):
                if isinstance(seg.get("net_revenue"), (int, float)):
                    buckets["revenue"].append(float(seg["net_revenue"]))
                for k in ("gross_profit", "net_profit"):
                    if isinstance(seg.get(k), (int, float)):
                        buckets["profit"].append(float(seg[k]))
                if isinstance(seg.get("gross_margin_percentage"), (int, float)):
                    buckets["margin"].append(float(seg["gross_margin_percentage"]))
        if obs.get("segments"):
            seg_sum = sum(
                float(s["net_revenue"])
                for s in obs["segments"]
                if isinstance(s, dict) and isinstance(s.get("net_revenue"), (int, float))
            )
            buckets["revenue"].append(seg_sum)
            buckets["all"].append(seg_sum)

        for pk in ("period_a", "period_b"):
            p_obj = obs.get(pk)
            if isinstance(p_obj, dict) and isinstance(p_obj.get("net_revenue"), (int, float)):
                buckets["revenue"].append(float(p_obj["net_revenue"]))

        var = obs.get("variance")
        if isinstance(var, dict):
            if isinstance(var.get("revenue_delta"), (int, float)):
                buckets["revenue"].append(float(var["revenue_delta"]))
                buckets["revenue"].append(abs(float(var["revenue_delta"])))

    return buckets


def _extract_currency_and_pct_tokens(text: str) -> Tuple[List[Tuple[str, float]], List[Tuple[str, float]]]:
    currency_matches = re.findall(
        r"\$\s*([0-9][0-9,]*(?:\.[0-9]+)?)|([0-9][0-9,]*(?:\.[0-9]+)?)\s*(?:USD|دولار)",
        text,
    )
    pct_matches = re.findall(r"([0-9][0-9,]*(?:\.[0-9]+)?)\s*%", text)
    currencies: List[Tuple[str, float]] = []
    pcts: List[Tuple[str, float]] = []
    for g1, g2 in currency_matches:
        raw = g1 or g2
        if raw:
            currencies.append((f"${raw}", float(raw.replace(",", ""))))
    for p in pct_matches:
        if p:
            pcts.append((f"{p}%", float(p.replace(",", ""))))
    return currencies, pcts


def _matches_any(val: float, candidates: List[float], tol: float = 0.15) -> bool:
    return any(abs(val - c) <= tol for c in candidates)


def find_financial_contradictions(
    text: str,
    observations: List[Dict[str, Any]],
) -> List[str]:
    """Checks text against tool observations for fabricated numbers or metric-swapped claims.

    Returns a list of human-readable contradiction descriptions (empty if fully grounded).
    """
    if not text or not isinstance(text, str):
        return []

    currencies, pcts = _extract_currency_and_pct_tokens(text)
    if not currencies and not pcts:
        return []

    if not observations:
        tokens = [t for t, _ in currencies] + [t for t, _ in pcts]
        return [f"Unbacked financial figures without tool execution: {', '.join(tokens)}"]

    buckets = extract_metric_buckets(observations)
    contradictions: List[str] = []

    # 1. Global number presence check
    for tok, val in currencies + pcts:
        if not _matches_any(val, buckets["all"]):
            contradictions.append(f"Figure {tok} not found in tool outputs")

    # 2. Metric-bound clause check (catches swapped Revenue vs Gross Profit)
    # Split on sentence boundaries and conjunctions ('and', 'و' before metric names), never on decimal points
    clauses = re.split(
        r"(?:\n|;|\||،|\.(?=\s|$)|\s+\band\b\s+|\s+و(?=(?:إجمالي|صافي|الربح|المبيعات|الإيرادات|هامش)))+",
        text,
    )
    for clause in clauses:
        cl = clause.lower().strip()
        if not cl:
            continue
        cl_curr, cl_pct = _extract_currency_and_pct_tokens(clause)
        has_rev_kw = any(kw in cl for kw in _REVENUE_KEYWORDS)
        has_prof_kw = any(kw in cl for kw in _PROFIT_KEYWORDS)
        has_marg_kw = any(kw in cl for kw in _MARGIN_KEYWORDS)

        if has_rev_kw and not has_prof_kw and cl_curr and buckets["revenue"]:
            for tok, val in cl_curr:
                if not _matches_any(val, buckets["revenue"]):
                    contradictions.append(
                        f"Revenue claim {tok} does not match observed revenue {buckets['revenue']}"
                    )

        if has_prof_kw and not has_rev_kw and cl_curr and buckets["profit"]:
            for tok, val in cl_curr:
                if not _matches_any(val, buckets["profit"]):
                    contradictions.append(
                        f"Gross Profit claim {tok} does not match observed gross profit {buckets['profit']}"
                    )

        if has_marg_kw and cl_pct and buckets["margin"]:
            for tok, val in cl_pct:
                if not _matches_any(val, buckets["margin"]):
                    contradictions.append(
                        f"Margin claim {tok} does not match observed margin {buckets['margin']}"
                    )

    return contradictions


def _format_verified_summary(observations: List[Dict[str, Any]], language: str) -> str:
    """Formats verified summary metrics directly from deterministic tool observations."""
    for obs in reversed(observations):
        if isinstance(obs, dict) and "net_revenue" in obs and "profit_metrics" in obs:
            rev = obs["net_revenue"]
            units = obs.get("net_units")
            orders = obs.get("total_orders")
            pm = obs.get("profit_metrics") or {}
            gp = pm.get("gross_profit", pm.get("net_profit", "UNAVAILABLE"))
            gm = pm.get("gross_margin_percentage", "UNAVAILABLE")
            if language == "ar":
                gp_str = f"${gp:,.2f}" if isinstance(gp, (int, float)) else str(gp)
                gm_str = f"{gm}%" if isinstance(gm, (int, float)) else str(gm)
                return (
                    f"تم حجب الادعاء المالي غير المطابق لنتائج الأدوات. "
                    f"الأرقام المعتمدة من التحليل الفعلي هي: "
                    f"المبيعات ${rev:,.2f}، إجمالي الربح {gp_str}، الهامش {gm_str}، "
                    f"الوحدات {units}، الطلبات {orders}."
                )
            gp_str = f"${gp:,.2f}" if isinstance(gp, (int, float)) else str(gp)
            gm_str = f"{gm}%" if isinstance(gm, (int, float)) else str(gm)
            return (
                f"Contradictory financial claim blocked. "
                f"Verified tool metrics are: "
                f"Revenue ${rev:,.2f}, Gross Profit {gp_str}, Margin {gm_str}, "
                f"Units {units}, Orders {orders}."
            )
    if language == "ar":
        return "تم حجب الأرقام المالية غير المطابقة لنتائج أدوات التحليل المعتمدة."
    return "Unverified or contradictory financial figures were blocked."


def validate_and_ground_response(
    final_answer: str,
    user_query: str,
    dataset_columns: List[str],
    language: str = "en",
    tool_calls_history: Optional[List[Dict[str, Any]]] = None,
) -> str:
    """Programmatically enforces grounding against dataset columns and tool outputs."""
    if not final_answer or not isinstance(final_answer, str):
        return final_answer

    cols_lower = [str(c).strip().lower() for c in (dataset_columns or [])]
    answer_lower = final_answer.lower()
    query_lower = (user_query or "").lower()

    has_unavailability_disclaimer = any(m in answer_lower for m in _UNAVAILABILITY_MARKERS)

    missing_queried: List[Dict[str, Any]] = []
    fabricated_in_answer: List[Dict[str, Any]] = []

    for spec in _UNBACKED_CONCEPT_SPECS:
        col_exists = any(any(kw in col for kw in spec["col_keywords"]) for col in cols_lower)
        if col_exists:
            continue

        asked_in_query = any(kw in query_lower for kw in spec["text_keywords"])
        mentioned_in_answer = any(kw in answer_lower for kw in spec["text_keywords"])

        if asked_in_query and not has_unavailability_disclaimer:
            missing_queried.append(spec)
        elif mentioned_in_answer and not has_unavailability_disclaimer:
            fabricated_in_answer.append(spec)

    if fabricated_in_answer or missing_queried:
        flagged = fabricated_in_answer or missing_queried
        cols_display = ", ".join(dataset_columns) if dataset_columns else "none"
        if language == "ar":
            labels = "، ".join(s["ar_label"] for s in flagged)
            return (
                f"هذه البيانات غير متوفرة في ملف المبيعات المرفوع: ({labels}). "
                f"الأعمدة المتوفرة فعلياً في البيانات هي: [{cols_display}]. "
                "لا يمكن حساب أو استنتاج تكاليف أو أسباب غير موجودة في البيانات."
            )
        labels = ", ".join(s["en_label"] for s in flagged)
        return (
            f"The requested data ({labels}) is unavailable in the uploaded CSV dataset. "
            f"Available dataset columns are: [{cols_display}]. "
            "I cannot fabricate expenses, shipping costs, or unsupported causes."
        )

    # Normalize Net Profit -> Gross Profit when no expense/shipping/tax columns exist
    has_opex_cols = any(
        any(kw in col for kw in spec["col_keywords"])
        for spec in _UNBACKED_CONCEPT_SPECS
        for col in cols_lower
    )
    if not has_opex_cols and not has_unavailability_disclaimer:
        final_answer = final_answer.replace("Net Profit", "Gross Profit").replace("net profit", "gross profit")
        final_answer = final_answer.replace("صافي الربح", "إجمالي الربح")

    # Strict financial number & metric-binding check against tool observations
    if tool_calls_history is not None:
        successful_obs = [
            tc.get("observation", {})
            for tc in tool_calls_history
            if tc.get("status") == "success" and isinstance(tc.get("observation"), dict)
        ]
        contradictions = find_financial_contradictions(final_answer, successful_obs)
        if contradictions:
            return _format_verified_summary(successful_obs, language)

    return final_answer
