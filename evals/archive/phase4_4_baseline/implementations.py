"""RetailMind AI — Deterministic Python Tool Implementations.

All calculations are performed deterministically with zero LLM math hallucinations.
"""

import math
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional
import numpy as np
import pandas as pd

from src.retailmind.data.grounding import find_financial_contradictions
from src.retailmind.config import settings
import csv
import logging
from src.retailmind.data.loader import DatasetManager, ProcessedDataset, sanitize_cell_value
from src.retailmind.tools.schemas import (
    AnomalyItem,
    ComparePeriodsInput,
    ComparePeriodsOutput,
    DetectAnomaliesInput,
    DetectAnomaliesOutput,
    GenerateReportInput,
    GenerateReportOutput,
    GroupSummary,
    InspectDatasetInput,
    InspectDatasetOutput,
    ProductRankItem,
    RankProductsInput,
    RankProductsOutput,
    SegmentItem,
    SegmentSalesInput,
    SegmentSalesOutput,
    SummarizeSalesInput,
    SummarizeSalesOutput,
    ValidateDatasetInput,
    ValidateDatasetOutput,
    ValidationIssueItem,
)


logger = logging.getLogger("retailmind.tools.implementations")


def _validate_iso_date(date_str: str, field_name: str) -> str:
    """Validates an ISO calendar date string (YYYY-MM-DD)."""
    if not isinstance(date_str, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date_str.strip()):
        raise ValueError(f"Invalid {field_name} '{date_str}': expected YYYY-MM-DD format.")
    clean = date_str.strip()
    try:
        datetime.strptime(clean, "%Y-%m-%d")
    except ValueError as exc:
        raise ValueError(f"Invalid {field_name} '{date_str}': not a valid calendar date.") from exc
    return clean


def _validate_and_filter_dates(
    df: pd.DataFrame,
    start_date: Optional[str],
    end_date: Optional[str],
) -> tuple[pd.DataFrame, Optional[str], Optional[str]]:
    """Validates optional start_date/end_date and filters DataFrame inclusively."""
    clean_start = _validate_iso_date(start_date, "start_date") if start_date is not None else None
    clean_end = _validate_iso_date(end_date, "end_date") if end_date is not None else None
    if clean_start and clean_end and clean_start > clean_end:
        raise ValueError(
            f"Invalid date range: start_date '{clean_start}' cannot be after end_date '{clean_end}'."
        )
    filtered = df
    if clean_start:
        filtered = filtered[filtered["date"] >= clean_start]
    if clean_end:
        filtered = filtered[filtered["date"] <= clean_end]
    return filtered, clean_start, clean_end


def _compute_returns_metrics(df: pd.DataFrame) -> Dict[str, Any]:
    """Computes explicit return metrics without double-deducting from net_revenue."""
    if len(df) == 0:
        return {
            "return_rows_count": 0,
            "affected_orders_count": 0,
            "affected_orders_determinable": True,
            "affected_orders_status": "NO_RETURNS",
            "returned_units": 0.0,
            "returns_value": 0.0,
            "gross_sales_before_returns": 0.0,
            "net_revenue_impact": 0.0,
            "return_rate_percentage_of_gross_sales": None,
            "definitions": {
                "return_rows_count": "Number of line-item rows with negative quantity (quantity < 0).",
                "affected_orders_count": "Distinct order_ids among return rows when all return rows have order_id; null if undeterminable.",
                "returned_units": "Absolute total units returned across return rows.",
                "returns_value": "Absolute monetary value of returned items.",
                "net_revenue_impact": "Signed monetary impact of returns (already reflected in net_revenue; not deducted twice).",
            },
        }

    returns_df = df[df["quantity"] < 0]
    sales_df = df[df["quantity"] > 0]

    return_rows_count = int(len(returns_df))
    returned_units = round(float(abs(returns_df["quantity"].sum())), 2) if return_rows_count > 0 else 0.0
    returns_value = round(float(abs(returns_df["line_revenue"].sum())), 2) if return_rows_count > 0 else 0.0
    gross_sales = round(float(sales_df["line_revenue"].sum()), 2) if len(sales_df) > 0 else 0.0
    net_revenue_impact = round(float(returns_df["line_revenue"].sum()), 2) if return_rows_count > 0 else 0.0
    return_rate_pct = round((returns_value / gross_sales * 100.0), 2) if gross_sales > 0 else None

    if return_rows_count == 0:
        affected_orders_count: Optional[int] = 0
        affected_orders_determinable = True
        affected_orders_status = "NO_RETURNS"
    elif "order_id" in returns_df.columns:
        order_vals = returns_df["order_id"].fillna("").astype(str).str.strip()
        non_empty = order_vals[~order_vals.str.lower().isin(("", "nan", "none", "null"))]
        if len(non_empty) == return_rows_count:
            affected_orders_count = int(non_empty.nunique())
            affected_orders_determinable = True
            affected_orders_status = "EXACT_DISTINCT_ORDER_IDS"
        else:
            affected_orders_count = None
            affected_orders_determinable = False
            affected_orders_status = "UNDETERMINABLE_PARTIAL_ORDER_ID"
    else:
        affected_orders_count = None
        affected_orders_determinable = False
        affected_orders_status = "UNDETERMINABLE_MISSING_ORDER_ID"

    return {
        "return_rows_count": return_rows_count,
        "affected_orders_count": affected_orders_count,
        "affected_orders_determinable": affected_orders_determinable,
        "affected_orders_status": affected_orders_status,
        "returned_units": returned_units,
        "returns_value": returns_value,
        "gross_sales_before_returns": gross_sales,
        "net_revenue_impact": net_revenue_impact,
        "return_rate_percentage_of_gross_sales": return_rate_pct,
        "definitions": {
            "return_rows_count": "Number of line-item rows with negative quantity (quantity < 0).",
            "affected_orders_count": "Distinct order_ids among return rows when all return rows have order_id; null if undeterminable.",
            "returned_units": "Absolute total units returned across return rows.",
            "returns_value": "Absolute monetary value of returned items.",
            "net_revenue_impact": "Signed monetary impact of returns (already reflected in net_revenue; not deducted twice).",
        },
    }


def count_distinct_orders(df: pd.DataFrame) -> int:
    """Computes distinct order count: distinct non-empty order_ids, plus rows lacking an order_id."""
    if len(df) == 0:
        return 0
    if "order_id" in df.columns:
        valid_orders = df["order_id"].dropna()
        valid_orders = valid_orders[valid_orders.astype(str).str.strip().ne("")]
        distinct_named = int(valid_orders.nunique())
        missing_count = len(df) - len(valid_orders)
        return distinct_named + missing_count
    return len(df)


def inspect_dataset(args: InspectDatasetInput) -> Dict[str, Any]:
    """Inspects structural overview and metadata of the uploaded dataset."""
    dataset = DatasetManager.get_dataset(args.session_id)
    raw_df = dataset.raw_df

    detected_types = {col: str(raw_df[col].dtype) for col in raw_df.columns}
    sample_rows = raw_df.head(args.sample_size).to_dict(orient="records")

    output = InspectDatasetOutput(
        status="success",
        total_rows=len(raw_df),
        columns=raw_df.columns.tolist(),
        detected_types=detected_types,
        date_range={"start_date": dataset.date_range[0], "end_date": dataset.date_range[1]},
        sample_rows=sample_rows,
    )
    return output.model_dump()


def validate_dataset(args: ValidateDatasetInput) -> Dict[str, Any]:
    """Audits schema compliance, quarantined rows, and profit availability."""
    dataset = DatasetManager.get_dataset(args.session_id)

    issues = [
        ValidationIssueItem(
            row_index=i.row_index,
            issue_type=i.issue_type,
            column=i.column,
            details=i.details,
        )
        for i in dataset.issues
    ]

    output = ValidateDatasetOutput(
        status="success",
        is_valid=len(dataset.issues) == 0,
        total_rows=len(dataset.raw_df),
        valid_rows=len(dataset.valid_df),
        quarantined_rows=len(dataset.quarantined_df),
        has_cost_data=dataset.has_cost_data,
        duplicate_rows_count=dataset.duplicate_rows_count,
        issues_detected=issues,
    )
    return output.model_dump()


def summarize_sales(args: SummarizeSalesInput) -> Dict[str, Any]:
    """Computes exact sales totals, units, returns metrics, and net revenue with deterministic math."""
    dataset = DatasetManager.get_dataset(args.session_id)
    df, clean_start, clean_end = _validate_and_filter_dates(
        dataset.valid_df.copy(), args.start_date, args.end_date
    )

    total_orders = count_distinct_orders(df)
    net_units = float(df["quantity"].sum()) if len(df) > 0 else 0.0
    net_revenue = float(df["line_revenue"].sum()) if len(df) > 0 else 0.0
    returns_metrics = _compute_returns_metrics(df)

    if not math.isfinite(net_units) or not math.isfinite(net_revenue):
        raise ValueError("Non-finite numerical result detected in sales summary.")

    # Profit and margin policy: only if cost is present for all valid rows
    if dataset.has_cost_data and len(df) > 0:
        gross_profit = float(df["line_profit"].sum())
        if not math.isfinite(gross_profit):
            raise ValueError("Non-finite profit detected in sales summary.")
        margin_pct = float((gross_profit / net_revenue * 100.0) if net_revenue != 0 else 0.0)
        profit_metrics = {
            "available": True,
            "profit_type": "GROSS_PROFIT_ONLY",
            "gross_profit": round(gross_profit, 2),
            "net_profit": round(gross_profit, 2),  # Deprecated alias for gross_profit (no opex/shipping/tax)
            "net_profit_note": "Deprecated alias for gross_profit; operating expenses, shipping, and taxes are not included.",
            "gross_margin_percentage": round(margin_pct, 2),
        }
    else:
        profit_metrics = {
            "available": False,
            "profit_type": "GROSS_PROFIT_ONLY",
            "gross_profit": "UNAVAILABLE",
            "net_profit": "UNAVAILABLE",
            "gross_margin_percentage": "UNAVAILABLE",
            "reason": "unit_cost column is missing or incomplete in dataset",
        }

    groups_summary = None
    if args.group_by and args.group_by in df.columns and total_orders > 0:
        grouped = df.groupby(args.group_by)
        groups_list = []
        for name, g in grouped:
            g_units = float(g["quantity"].sum())
            g_rev = float(g["line_revenue"].sum())
            g_profit = float(g["line_profit"].sum()) if dataset.has_cost_data else None
            g_profit_rounded = round(g_profit, 2) if g_profit is not None else None
            g_margin = round((g_profit / g_rev * 100.0) if g_rev != 0 else 0.0, 2) if g_profit is not None else None
            groups_list.append(
                GroupSummary(
                    group_name=str(name),
                    net_units=round(g_units, 2),
                    net_revenue=round(g_rev, 2),
                    gross_profit=g_profit_rounded,
                    gross_margin_percentage=g_margin,
                    net_profit=g_profit_rounded,
                )
            )
        groups_summary = groups_list

    output = SummarizeSalesOutput(
        status="success",
        date_filter={"start_date": clean_start, "end_date": clean_end},
        total_orders=total_orders,
        net_units=round(net_units, 2),
        net_revenue=round(net_revenue, 2),
        currency="USD",
        profit_metrics=profit_metrics,
        returns_metrics=returns_metrics,
        groups=groups_summary,
    )
    return output.model_dump()


def rank_products(args: RankProductsInput) -> Dict[str, Any]:
    """Ranks products by revenue, units, or profit with exact revenue share and optional date filtering."""
    dataset = DatasetManager.get_dataset(args.session_id)
    if args.metric == "profit" and not dataset.has_cost_data:
        raise ValueError("Cannot rank by profit: unit_cost data is UNAVAILABLE.")

    df, clean_start, clean_end = _validate_and_filter_dates(
        dataset.valid_df.copy(), args.start_date, args.end_date
    )

    if len(df) == 0:
        return RankProductsOutput(
            status="success",
            metric=args.metric,
            order="ascending" if args.ascending else "descending",
            date_filter={"start_date": clean_start, "end_date": clean_end},
            rankings=[],
        ).model_dump()

    total_revenue = float(df["line_revenue"].sum())

    # Group by product
    agg_dict = {
        "quantity": "sum",
        "line_revenue": "sum",
    }
    if "category" in df.columns:
        agg_dict["category"] = "first"
    if dataset.has_cost_data:
        agg_dict["line_profit"] = "sum"

    grouped = df.groupby("product", as_index=False).agg(agg_dict)

    sort_col = "line_revenue"
    if args.metric == "units":
        sort_col = "quantity"
    elif args.metric == "profit":
        sort_col = "line_profit"

    grouped = grouped.sort_values(by=sort_col, ascending=args.ascending).head(args.top_n)

    rankings: List[ProductRankItem] = []
    for rank_idx, (_, row) in enumerate(grouped.iterrows(), start=1):
        prod_rev = float(row["line_revenue"])
        share_pct = (prod_rev / total_revenue * 100.0) if total_revenue != 0 else 0.0
        raw_profit = float(row["line_profit"]) if dataset.has_cost_data else None
        profit_val = round(raw_profit, 2) if raw_profit is not None else None
        margin_val = round((raw_profit / prod_rev * 100.0) if prod_rev != 0 else 0.0, 2) if raw_profit is not None else None

        rankings.append(
            ProductRankItem(
                rank=rank_idx,
                product=str(row["product"]),
                category=str(row.get("category", "Uncategorized")),
                units=round(float(row["quantity"]), 2),
                net_revenue=round(prod_rev, 2),
                gross_profit=profit_val,
                gross_margin_percentage=margin_val,
                net_profit=profit_val,
                revenue_share_percentage=round(share_pct, 2),
            )
        )

    output = RankProductsOutput(
        status="success",
        metric=args.metric,
        order="ascending" if args.ascending else "descending",
        date_filter={"start_date": clean_start, "end_date": clean_end},
        rankings=rankings,
    )
    return output.model_dump()


def compare_periods(args: ComparePeriodsInput) -> Dict[str, Any]:
    """Compares sales volume and revenue delta between two temporal intervals."""
    dataset = DatasetManager.get_dataset(args.session_id)
    base_df = dataset.valid_df.copy()

    # Period A
    df_a, a_start, a_end = _validate_and_filter_dates(base_df, args.period_a.start_date, args.period_a.end_date)
    rev_a = float(df_a["line_revenue"].sum()) if len(df_a) > 0 else 0.0
    units_a = float(df_a["quantity"].sum()) if len(df_a) > 0 else 0.0
    orders_a = count_distinct_orders(df_a)

    # Period B
    df_b, b_start, b_end = _validate_and_filter_dates(base_df, args.period_b.start_date, args.period_b.end_date)
    rev_b = float(df_b["line_revenue"].sum()) if len(df_b) > 0 else 0.0
    units_b = float(df_b["quantity"].sum()) if len(df_b) > 0 else 0.0
    orders_b = count_distinct_orders(df_b)

    rev_delta = rev_b - rev_a
    # FIX B2: Mathematical convention for revenue growth from zero / negative base
    if rev_a == 0.0:
        if rev_b == 0.0:
            rev_growth = 0.0
            rev_growth_status = "UNCHANGED_ZERO_BASE"
        else:
            rev_growth = None
            rev_growth_status = "UNDEFINED_PREVIOUS_PERIOD_ZERO"
    elif rev_a < 0.0:
        rev_growth = round((rev_delta / abs(rev_a)) * 100.0, 2)
        rev_growth_status = "NEGATIVE_BASE_REVENUE"
    else:
        rev_growth = round((rev_delta / rev_a) * 100.0, 2)
        rev_growth_status = "CALCULATED"

    units_delta = units_b - units_a
    # FIX B2: Mathematical convention for units growth from zero / negative base
    if units_a == 0.0:
        if units_b == 0.0:
            units_growth = 0.0
            units_growth_status = "UNCHANGED_ZERO_BASE"
        else:
            units_growth = None
            units_growth_status = "UNDEFINED_PREVIOUS_PERIOD_ZERO"
    elif units_a < 0.0:
        units_growth = round((units_delta / abs(units_a)) * 100.0, 2)
        units_growth_status = "NEGATIVE_BASE_UNITS"
    else:
        units_growth = round((units_delta / units_a) * 100.0, 2)
        units_growth_status = "CALCULATED"

    output = ComparePeriodsOutput(
        status="success",
        period_a={
            "label": f"{args.period_a.start_date} to {args.period_a.end_date}",
            "net_revenue": round(rev_a, 2),
            "net_units": round(units_a, 2),
            "orders_count": orders_a,
        },
        period_b={
            "label": f"{args.period_b.start_date} to {args.period_b.end_date}",
            "net_revenue": round(rev_b, 2),
            "net_units": round(units_b, 2),
            "orders_count": orders_b,
        },
        variance={
            "revenue_delta": round(rev_delta, 2),
            "revenue_growth_percentage": rev_growth,
            "revenue_growth_status": rev_growth_status,
            "units_delta": round(units_delta, 2),
            "units_growth_percentage": units_growth,
            "units_growth_status": units_growth_status,
        },
    )
    return output.model_dump()


def detect_anomalies(args: DetectAnomaliesInput) -> Dict[str, Any]:
    """Identifies statistical sales anomalies using Z-score or IQR thresholds."""
    if not math.isfinite(args.threshold) or args.threshold <= 0:
        return {
            "status": "error",
            "error_code": "INVALID_THRESHOLD",
            "message": f"Threshold must be a finite, positive number. Got: {args.threshold}",
        }

    dataset = DatasetManager.get_dataset(args.session_id)
    df = dataset.valid_df.copy()

    if len(df) < 3:
        return DetectAnomaliesOutput(
            status="success",
            method_used=args.method,
            column_analyzed=args.column,
            anomalies_count=0,
            anomalies=[],
        ).model_dump()

    target_series = df["line_revenue"] if args.column == "revenue" else df[args.column].astype(float)
    anomalies: List[AnomalyItem] = []

    if args.method == "zscore":
        mean = float(target_series.mean())
        std = float(target_series.std(ddof=1))
        # Handle zero variance or constant-value column
        if std == 0.0 or not math.isfinite(std):
            return DetectAnomaliesOutput(
                status="success",
                method_used=args.method,
                column_analyzed=args.column,
                anomalies_count=0,
                anomalies=[],
            ).model_dump()

        z_scores = (target_series - mean) / std
        outliers = df[np.abs(z_scores) >= args.threshold]
        for idx in outliers.index:
            row = df.loc[idx]
            score = float(z_scores.loc[idx])
            anomalies.append(
                AnomalyItem(
                    order_id=str(row.get("order_id", f"ROW-{idx}")),
                    date=str(row["date"]),
                    product=str(row["product"]),
                    value=round(float(target_series.loc[idx]), 2),
                    score=round(score, 2),
                    description=f"Transaction value deviates {round(score, 2)} standard deviations from mean ({round(mean, 2)})",
                )
            )
    elif args.method == "iqr":
        q25 = float(target_series.quantile(0.25))
        q75 = float(target_series.quantile(0.75))
        iqr = float(q75 - q25)
        # Handle zero variance or constant-value column
        if iqr == 0.0 or not math.isfinite(iqr):
            return DetectAnomaliesOutput(
                status="success",
                method_used=args.method,
                column_analyzed=args.column,
                anomalies_count=0,
                anomalies=[],
            ).model_dump()

        lower_bound = q25 - (args.threshold * iqr)
        upper_bound = q75 + (args.threshold * iqr)
        outliers = df[(target_series < lower_bound) | (target_series > upper_bound)]
        for idx in outliers.index:
            row = df.loc[idx]
            val = float(target_series.loc[idx])
            score_delta = val - (upper_bound if val > upper_bound else lower_bound)
            anomalies.append(
                AnomalyItem(
                    order_id=str(row.get("order_id", f"ROW-{idx}")),
                    date=str(row["date"]),
                    product=str(row["product"]),
                    value=round(val, 2),
                    score=round(score_delta, 2),
                    description=f"Transaction value outside IQR bounds [{round(lower_bound, 2)}, {round(upper_bound, 2)}] with threshold {args.threshold}",
                )
            )

    output = DetectAnomaliesOutput(
        status="success",
        method_used=args.method,
        column_analyzed=args.column,
        anomalies_count=len(anomalies),
        anomalies=anomalies,
    )
    return output.model_dump()


def segment_sales(args: SegmentSalesInput) -> Dict[str, Any]:
    """Segments sales across business dimensions like category or region with optional date filtering."""
    dataset = DatasetManager.get_dataset(args.session_id)
    df = dataset.valid_df.copy()

    if args.dimension not in df.columns:
        raise ValueError(f"Dimension '{args.dimension}' not present in dataset columns.")

    df, clean_start, clean_end = _validate_and_filter_dates(df, args.start_date, args.end_date)

    has_cost = bool(dataset.has_cost_data)
    profit_status = "AVAILABLE" if has_cost else "UNAVAILABLE"

    if len(df) == 0:
        return SegmentSalesOutput(
            status="success",
            dimension=args.dimension,
            date_filter={"start_date": clean_start, "end_date": clean_end},
            has_cost_data=has_cost,
            profit_status=profit_status,
            segments=[],
        ).model_dump()

    total_revenue = float(df["line_revenue"].sum())

    segments: List[SegmentItem] = []
    for dim_val, group_df in df.groupby(args.dimension):
        rev = float(group_df["line_revenue"].sum())
        units = float(group_df["quantity"].sum())
        orders = count_distinct_orders(group_df)
        pct = (rev / total_revenue * 100.0) if total_revenue != 0 else 0.0
        if has_cost:
            seg_profit = float(group_df["line_profit"].sum())
            seg_margin = (seg_profit / rev * 100.0) if rev != 0 else 0.0
            gp_val: Optional[float] = round(seg_profit, 2)
            gm_val: Optional[float] = round(seg_margin, 2)
        else:
            gp_val = None
            gm_val = None

        segments.append(
            SegmentItem(
                name=str(dim_val),
                net_orders=orders,
                net_units=round(units, 2),
                net_revenue=round(rev, 2),
                revenue_percentage=round(pct, 2),
                gross_profit=gp_val,
                gross_margin_percentage=gm_val,
            )
        )

    # Sort descending by net revenue
    segments.sort(key=lambda s: s.net_revenue, reverse=True)

    output = SegmentSalesOutput(
        status="success",
        dimension=args.dimension,
        date_filter={"start_date": clean_start, "end_date": clean_end},
        has_cost_data=has_cost,
        profit_status=profit_status,
        segments=segments,
    )
    return output.model_dump()


def generate_report(args: GenerateReportInput, is_approved: bool = False) -> Dict[str, Any]:
    """WRITE ACTION: Generates formatted executive report upon explicit human approval."""
    if not is_approved:
        return GenerateReportOutput(
            status="approval_required",
            error_code="PERMISSION_DENIED_PENDING_APPROVAL",
            message="Action 'generate_report' is a write operation and requires explicit human user authorization.",
            approval_status="DENIED_OR_PENDING",
            pending_action={
                "tool": "generate_report",
                "session_id": args.session_id,
                "title": args.title,
                "format": args.format,
            },
        ).model_dump()

    if args.format not in ("markdown", "csv"):
        return {
            "status": "error",
            "error_code": "INVALID_REPORT_FORMAT",
            "message": f"Unsupported report format '{args.format}'. Allowed formats are 'markdown' and 'csv'.",
        }

    # Ground-truth validation before writing report file (even when human-approved)
    if DatasetManager.has_dataset(args.session_id):
        ground_truth_obs: List[Dict[str, Any]] = [summarize_sales(SummarizeSalesInput(session_id=args.session_id))]
        ds_active = DatasetManager.get_dataset(args.session_id)
        if "category" in ds_active.valid_df.columns:
            ground_truth_obs.append(segment_sales(SegmentSalesInput(session_id=args.session_id, dimension="category")))
        if "region" in ds_active.valid_df.columns:
            ground_truth_obs.append(segment_sales(SegmentSalesInput(session_id=args.session_id, dimension="region")))
        ground_truth_obs.append(rank_products(RankProductsInput(session_id=args.session_id, metric="revenue", top_n=50)))

        text_chunks = [args.title]
        for section in args.sections:
            text_chunks.append(section.heading)
            text_chunks.append(section.content)
            if section.table_data:
                for row_dict in section.table_data:
                    text_chunks.append(" ".join(f"{k}: {v}" for k, v in row_dict.items()))

        contradictions = find_financial_contradictions("\n".join(text_chunks), ground_truth_obs)
        if contradictions:
            return {
                "status": "error",
                "error_code": "UNGROUNDED_FINANCIAL_CLAIM",
                "message": (
                    "Report generation blocked: financial claims contradict verified tool outputs: "
                    + "; ".join(contradictions)
                ),
            }

    # Human authorization verified: execute report persistence
    target_reports_dir = settings.reports_dir.resolve()
    target_reports_dir.mkdir(parents=True, exist_ok=True)
    timestamp_str = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    safe_title = "".join(c for c in args.title if c.isalnum() or c in (" ", "_", "-")).strip().replace(" ", "_").lower()

    # Normalize Net Profit -> Gross Profit in report text when dataset lacks opex/shipping/tax columns
    def _normalize_report_profit_term(text: str) -> str:
        return (
            text.replace("Net Profit", "Gross Profit")
            .replace("net profit", "gross profit")
            .replace("صافي الربح", "إجمالي الربح")
        )

    report_title = _normalize_report_profit_term(args.title)

    if args.format == "csv":
        filename = f"{safe_title}_{timestamp_str}.csv"
        report_path = (target_reports_dir / filename).resolve()

        output_rows: List[List[str]] = [
            ["Report Title", sanitize_cell_value(report_title)],
            ["Generated At (UTC)", datetime.now(timezone.utc).isoformat()],
            ["Session ID", sanitize_cell_value(args.session_id)],
            [],
        ]

        for section in args.sections:
            output_rows.append(["Section", sanitize_cell_value(_normalize_report_profit_term(section.heading))])
            output_rows.append(["Summary", sanitize_cell_value(_normalize_report_profit_term(section.content))])
            if section.table_data:
                table_headers = list(section.table_data[0].keys())
                sanitized_headers = [sanitize_cell_value(h) for h in table_headers]
                output_rows.append(sanitized_headers)
                for r in section.table_data:
                    row_vals = [sanitize_cell_value(str(r.get(h, ""))) for h in table_headers]
                    output_rows.append(row_vals)
            output_rows.append([])

        # Containment check before writing
        try:
            is_safe_location = report_path.is_relative_to(target_reports_dir) or str(report_path).startswith(str(target_reports_dir))
        except Exception:
            is_safe_location = False

        if not is_safe_location:
            return {
                "status": "error",
                "error_code": "UNAUTHORIZED_OUTPUT_PATH",
                "message": f"Export rejected: report path '{report_path}' is outside approved reports directory '{target_reports_dir}'.",
            }

        with open(report_path, "w", newline="", encoding="utf-8") as f:
            writer = csv.writer(f)
            writer.writerows(output_rows)

        file_bytes = report_path.stat().st_size

    else:
        # Markdown format
        filename = f"{safe_title}_{timestamp_str}.md"
        report_path = (target_reports_dir / filename).resolve()

        # Containment check before writing
        try:
            is_safe_location = report_path.is_relative_to(target_reports_dir) or str(report_path).startswith(str(target_reports_dir))
        except Exception:
            is_safe_location = False

        if not is_safe_location:
            return {
                "status": "error",
                "error_code": "UNAUTHORIZED_OUTPUT_PATH",
                "message": f"Export rejected: report path '{report_path}' is outside approved reports directory '{target_reports_dir}'.",
            }

        content_lines = [
            f"# {report_title}",
            f"*Generated on: {datetime.now(timezone.utc).isoformat()} (UTC)*",
            f"*Session: {args.session_id}*",
            "",
        ]

        for section in args.sections:
            content_lines.append(f"## {_normalize_report_profit_term(section.heading)}")
            content_lines.append(_normalize_report_profit_term(section.content))
            content_lines.append("")
            if section.table_data:
                # Format markdown table
                headers = list(section.table_data[0].keys())
                content_lines.append("| " + " | ".join(headers) + " |")
                content_lines.append("| " + " | ".join(["---"] * len(headers)) + " |")
                for r in section.table_data:
                    content_lines.append("| " + " | ".join(str(r.get(h, "")) for h in headers) + " |")
                content_lines.append("")

        full_text = "\n".join(content_lines)
        report_path.write_text(full_text, encoding="utf-8")
        file_bytes = len(full_text.encode("utf-8"))

    try:
        output_file_path = str(report_path.relative_to(settings.workspace_root.resolve()))
    except ValueError:
        output_file_path = str(report_path)

    return GenerateReportOutput(
        status="success",
        file_path=output_file_path,
        file_size_bytes=file_bytes,
        format=args.format,
        created_at=datetime.now(timezone.utc).isoformat(),
        approval_status="APPROVED",
    ).model_dump()
