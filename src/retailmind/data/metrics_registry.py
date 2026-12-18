"""RetailMind AI — Unified Metric Registry & Currency Formatting.

Single source of truth for canonical financial and operational metrics,
their units, rounding tolerances, formulas, and bilingual labels.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, Tuple


@dataclass(frozen=True)
class MetricSpec:
    metric_id: str
    kind: str  # "currency" | "pct" | "count"
    tolerance: float
    en_name: str
    ar_name: str
    formula: str


METRIC_REGISTRY: Dict[str, MetricSpec] = {
    "net_revenue": MetricSpec(
        metric_id="net_revenue",
        kind="currency",
        tolerance=0.05,
        en_name="Net Revenue",
        ar_name="صافي الإيرادات",
        formula="sum(quantity * unit_price) across valid rows (including returns)",
    ),
    "gross_sales_before_returns": MetricSpec(
        metric_id="gross_sales_before_returns",
        kind="currency",
        tolerance=0.05,
        en_name="Gross Sales Before Returns",
        ar_name="إجمالي المبيعات قبل المرتجعات",
        formula="sum(quantity * unit_price) where quantity > 0",
    ),
    "gross_profit": MetricSpec(
        metric_id="gross_profit",
        kind="currency",
        tolerance=0.05,
        en_name="Gross Profit",
        ar_name="إجمالي الربح",
        formula="sum(quantity * (unit_price - unit_cost)) when unit_cost is 100% available",
    ),
    "gross_margin_percentage": MetricSpec(
        metric_id="gross_margin_percentage",
        kind="pct",
        tolerance=0.10,
        en_name="Gross Margin %",
        ar_name="هامش الربح الإجمالي",
        formula="(gross_profit / net_revenue) * 100 when net_revenue > 0",
    ),
    "aov": MetricSpec(
        metric_id="aov",
        kind="currency",
        tolerance=0.05,
        en_name="Average Order Value",
        ar_name="متوسط قيمة الطلب",
        formula="net_revenue / total_orders",
    ),
    "returns_value": MetricSpec(
        metric_id="returns_value",
        kind="currency",
        tolerance=0.05,
        en_name="Returns Value",
        ar_name="قيمة المرتجعات",
        formula="abs(sum(quantity * unit_price)) where quantity < 0",
    ),
    "net_revenue_impact": MetricSpec(
        metric_id="net_revenue_impact",
        kind="currency",
        tolerance=0.05,
        en_name="Net Revenue Impact of Returns",
        ar_name="صافي أثر المرتجعات",
        formula="sum(quantity * unit_price) where quantity < 0",
    ),
    "return_rate_percentage_of_gross_sales": MetricSpec(
        metric_id="return_rate_percentage_of_gross_sales",
        kind="pct",
        tolerance=0.10,
        en_name="Return Rate %",
        ar_name="نسبة المرتجعات من إجمالي المبيعات",
        formula="(returns_value / gross_sales_before_returns) * 100",
    ),
    "revenue_share_percentage": MetricSpec(
        metric_id="revenue_share_percentage",
        kind="pct",
        tolerance=0.10,
        en_name="Revenue Share %",
        ar_name="حصة الإيرادات",
        formula="(group_net_revenue / total_net_revenue) * 100",
    ),
    "revenue_growth_percentage": MetricSpec(
        metric_id="revenue_growth_percentage",
        kind="pct",
        tolerance=0.10,
        en_name="Revenue Growth %",
        ar_name="نسبة نمو الإيرادات",
        formula="((period_b_revenue - period_a_revenue) / period_a_revenue) * 100",
    ),
    "revenue_delta": MetricSpec(
        metric_id="revenue_delta",
        kind="currency",
        tolerance=0.05,
        en_name="Revenue Delta",
        ar_name="فرق الإيرادات",
        formula="period_b_revenue - period_a_revenue",
    ),
    "profit_delta": MetricSpec(
        metric_id="profit_delta",
        kind="currency",
        tolerance=0.05,
        en_name="Profit Delta",
        ar_name="فرق الربح",
        formula="period_b_profit - period_a_profit",
    ),
    "net_units": MetricSpec(
        metric_id="net_units",
        kind="count",
        tolerance=0.01,
        en_name="Net Units",
        ar_name="صافي الوحدات",
        formula="sum(quantity)",
    ),
    "total_orders": MetricSpec(
        metric_id="total_orders",
        kind="count",
        tolerance=0.01,
        en_name="Total Orders",
        ar_name="عدد الطلبات الفريدة",
        formula="count(distinct order_id) + unkeyed rows",
    ),
    "returned_units": MetricSpec(
        metric_id="returned_units",
        kind="count",
        tolerance=0.01,
        en_name="Returned Units",
        ar_name="الوحدات المرتجعة",
        formula="abs(sum(quantity)) where quantity < 0",
    ),
    "return_rows_count": MetricSpec(
        metric_id="return_rows_count",
        kind="count",
        tolerance=0.01,
        en_name="Return Rows",
        ar_name="صفوف المرتجعات",
        formula="count(rows where quantity < 0)",
    ),
    "affected_orders_count": MetricSpec(
        metric_id="affected_orders_count",
        kind="count",
        tolerance=0.01,
        en_name="Affected Return Orders",
        ar_name="الطلبات المتأثرة بالمرتجعات",
        formula="count(distinct order_id where quantity < 0)",
    ),
}


CURRENCY_SYMBOLS: Dict[str, Tuple[str, ...]] = {
    "USD": ("$", "usd", "دولار"),
    "SAR": ("sar", "ريال", "ر.س"),
    "AED": ("aed", "درهم", "د.إ"),
    "YER": ("yer", "ريال"),
    "EUR": ("eur", "€", "يورو"),
    "GBP": ("gbp", "£", "جنيه"),
    "EGP": ("egp", "جنيه"),
}


def get_metric_tolerance(metric_id: str, default: float = 0.05) -> float:
    spec = METRIC_REGISTRY.get(metric_id)
    return spec.tolerance if spec else default


def format_currency_value(amount: float, currency: str = "USD") -> str:
    """Formats a monetary figure using the dataset's actual confirmed currency (never assumes USD)."""
    curr = str(currency or "USD").strip().upper()
    if curr == "USD":
        return f"-${abs(amount):,.2f}" if amount < 0 else f"${amount:,.2f}"
    return f"{amount:,.2f} {curr}"
