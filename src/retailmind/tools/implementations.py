"""RetailMind AI — Deterministic Python Tool Implementations.

All calculations are performed deterministically with zero LLM math hallucinations.
"""

import hashlib
import math
import re
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional
import numpy as np
import pandas as pd

from src.retailmind.data.grounding import find_financial_contradictions, validate_and_ground_response
from src.retailmind.config import settings
import csv
import logging
from src.retailmind.data.loader import (
    DatasetManager,
    ProcessedDataset,
    classify_column_sensitivity,
    format_currency_amount,
    normalize_header_token,
    normalize_numeric_string,
    sanitize_cell_value,
)
from src.retailmind.tools.schemas import (
    AggregationSpec,
    AnalyzeDataInput,
    AnalyzeDataOutput,
    AnomalyItem,
    ComparePeriodsInput,
    ComparePeriodsOutput,
    DetectAnomaliesInput,
    DetectAnomaliesOutput,
    FilterCondition,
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


def profile_dataset_columns(dataset: ProcessedDataset) -> Dict[str, Dict[str, Any]]:
    """Profiles every column in the dataset into semantic roles without exposing sensitive values."""
    df = dataset.valid_df if len(dataset.valid_df) > 0 else dataset.raw_df
    profiles: Dict[str, Dict[str, Any]] = {}
    for col in dataset.raw_df.columns:
        col_str = str(col)
        is_sensitive = classify_column_sensitivity(col_str)
        series = df[col_str] if col_str in df.columns else dataset.raw_df[col_str]
        total_n = len(series)
        clean_series = series.replace({"": np.nan, "nan": np.nan, "None": np.nan, "null": np.nan})
        null_count = int(clean_series.isna().sum())
        non_null = clean_series.dropna()
        unique_count = int(non_null.nunique()) if len(non_null) > 0 else 0

        if is_sensitive:
            profiles[col_str] = {
                "semantic_type": "sensitive",
                "is_sensitive": True,
                "null_count": null_count,
                "unique_count": unique_count,
                "sample_values": ["[REDACTED]"],
            }
            continue

        if col_str == "date" or pd.api.types.is_datetime64_any_dtype(series):
            profiles[col_str] = {
                "semantic_type": "date",
                "is_sensitive": False,
                "null_count": null_count,
                "unique_count": unique_count,
                "min": str(non_null.min()) if len(non_null) > 0 else None,
                "max": str(non_null.max()) if len(non_null) > 0 else None,
            }
            continue

        # Check numeric metric capability
        if pd.api.types.is_numeric_dtype(series):
            num_vals = pd.to_numeric(non_null, errors="coerce").dropna()
        else:
            num_vals = pd.to_numeric(non_null.astype(str).map(normalize_numeric_string), errors="coerce").dropna()

        is_numeric = len(non_null) > 0 and (len(num_vals) / max(len(non_null), 1)) >= 0.9
        if is_numeric and col_str not in ("order_id",):
            profiles[col_str] = {
                "semantic_type": "numeric_metric",
                "is_sensitive": False,
                "null_count": null_count,
                "unique_count": unique_count,
                "min": round(float(num_vals.min()), 4),
                "max": round(float(num_vals.max()), 4),
                "mean": round(float(num_vals.mean()), 4),
            }
            continue

        if col_str == "order_id" or (total_n >= 10 and unique_count / max(len(non_null), 1) > 0.85 and col_str not in ("product",)):
            profiles[col_str] = {
                "semantic_type": "identifier",
                "is_sensitive": False,
                "null_count": null_count,
                "unique_count": unique_count,
            }
            continue

        top_vals = [str(v) for v in non_null.value_counts().head(5).index.tolist()]
        profiles[col_str] = {
            "semantic_type": "categorical_dimension",
            "is_sensitive": False,
            "null_count": null_count,
            "unique_count": unique_count,
            "top_values": top_vals,
        }
    return profiles


def inspect_dataset(args: InspectDatasetInput) -> Dict[str, Any]:
    """Inspects structural overview, semantic column profiles, and redacted sample rows."""
    dataset = DatasetManager.get_dataset(args.session_id)
    raw_df = dataset.raw_df
    all_cols = raw_df.columns.tolist()
    total_cols = len(all_cols)

    all_profiles = profile_dataset_columns(dataset)
    detected_types = {col: prof["semantic_type"] for col, prof in all_profiles.items()}

    # Batched column profiling for wide datasets (e.g. 50-100+ columns)
    start_idx = min(args.column_offset, total_cols)
    end_idx = min(start_idx + args.column_limit, total_cols)
    batch_cols = all_cols[start_idx:end_idx]
    batch_profiles = {c: all_profiles[c] for c in batch_cols}

    dimensions = [c for c, p in all_profiles.items() if p["semantic_type"] == "categorical_dimension"]
    metrics = [c for c, p in all_profiles.items() if p["semantic_type"] == "numeric_metric"]
    if "line_revenue" in dataset.valid_df.columns:
        metrics.append("line_revenue")
    if dataset.has_cost_data and "line_profit" in dataset.valid_df.columns:
        metrics.append("line_profit")
    date_columns = [c for c, p in all_profiles.items() if p["semantic_type"] == "date"]
    sensitive_columns = [c for c, p in all_profiles.items() if p["is_sensitive"]]

    # Redact sensitive values and cap wide sample rows to batch columns to protect context & PII
    preview_cols = batch_cols if total_cols > 30 else all_cols
    sample_df = raw_df[preview_cols].head(args.sample_size).copy()
    for sc in sensitive_columns:
        if sc in sample_df.columns:
            sample_df[sc] = "[REDACTED]"
    sample_rows = sample_df.to_dict(orient="records")

    output = InspectDatasetOutput(
        status="success",
        total_rows=len(raw_df),
        total_columns=total_cols,
        returned_columns_range=f"{start_idx}..{end_idx}",
        has_more_columns=end_idx < total_cols,
        columns=all_cols,
        detected_types=detected_types,
        column_profiles=batch_profiles,
        dimensions=dimensions,
        metrics=metrics,
        date_columns=date_columns,
        sensitive_columns=sensitive_columns,
        currency=getattr(dataset, "currency", "USD"),
        column_mapping=getattr(dataset, "column_mapping", {}),
        available_analyses=getattr(dataset, "available_analyses", []),
        missing_optional_fields=getattr(dataset, "missing_optional_fields", []),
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
    if args.group_by:
        if args.group_by not in df.columns:
            raise ValueError(f"Group dimension '{args.group_by}' not present in dataset columns.")
        if classify_column_sensitivity(args.group_by):
            raise ValueError(f"Cannot group by sensitive column '{args.group_by}'.")
        if total_orders > 0:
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
            groups_list.sort(key=lambda x: x.net_revenue, reverse=True)
            groups_summary = groups_list[:100]

    output = SummarizeSalesOutput(
        status="success",
        date_filter={"start_date": clean_start, "end_date": clean_end},
        total_orders=total_orders,
        net_units=round(net_units, 2),
        net_revenue=round(net_revenue, 2),
        currency=getattr(dataset, "currency", "USD"),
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
        currency=getattr(dataset, "currency", "USD"),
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
        currency=getattr(dataset, "currency", "USD"),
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

    if args.column == "revenue":
        target_series = df["line_revenue"]
    else:
        if args.column not in df.columns:
            raise ValueError(f"Column '{args.column}' not present in dataset columns.")
        if classify_column_sensitivity(args.column):
            raise ValueError(f"Cannot run anomaly detection on sensitive column '{args.column}'.")
        if pd.api.types.is_numeric_dtype(df[args.column]):
            target_series = df[args.column].astype(float)
        else:
            target_series = pd.to_numeric(
                df[args.column].astype(str).map(normalize_numeric_string),
                errors="coerce",
            )
            if int(target_series.notna().sum()) < 3:
                raise ValueError(f"Column '{args.column}' does not contain enough numeric values for anomaly detection.")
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


def _compute_group_financial_metrics(group_df: pd.DataFrame, has_cost: bool) -> Dict[str, Any]:
    """Single source of truth for group-level financial & operational metrics.

    Reused by both segment_sales and analyze_data to guarantee identical formulas:
    - net_revenue = sum(line_revenue)
    - net_units = sum(quantity)
    - unique_orders = distinct order_ids (+ unkeyed rows)
    - gross_profit = sum(line_profit) when unit_cost is available
    - gross_margin_percentage = round((gross_profit / net_revenue) * 100, 2) for net_revenue > 0,
      0.0 for net_revenue == 0, and None for net_revenue < 0 (net returns).
    """
    rev = float(group_df["line_revenue"].sum())
    units = float(group_df["quantity"].sum())
    orders = count_distinct_orders(group_df)
    if has_cost:
        gp = float(group_df["line_profit"].sum())
        gp_val: Optional[float] = round(gp, 2)
        if rev > 0:
            gm_val: Optional[float] = round((gp / rev) * 100.0, 2)
        elif rev == 0:
            gm_val = 0.0
        else:
            gm_val = None
    else:
        gp_val = None
        gm_val = None
    return {
        "net_revenue": round(rev, 2),
        "net_units": round(units, 2),
        "unique_orders": orders,
        "gross_profit": gp_val,
        "gross_margin_percentage": gm_val,
    }


def segment_sales(args: SegmentSalesInput) -> Dict[str, Any]:
    """Segments sales across business dimensions like category or region with optional date filtering."""
    dataset = DatasetManager.get_dataset(args.session_id)
    df = dataset.valid_df.copy()

    if args.dimension not in df.columns:
        raise ValueError(f"Dimension '{args.dimension}' not present in dataset columns.")
    if classify_column_sensitivity(args.dimension):
        raise ValueError(f"Cannot segment by sensitive column '{args.dimension}'.")
    if args.secondary_dimension:
        if args.secondary_dimension not in df.columns:
            raise ValueError(f"Secondary dimension '{args.secondary_dimension}' not present in dataset columns.")
        if classify_column_sensitivity(args.secondary_dimension):
            raise ValueError(f"Cannot segment by sensitive column '{args.secondary_dimension}'.")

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
    group_cols = [args.dimension, args.secondary_dimension] if args.secondary_dimension else args.dimension
    for dim_val, group_df in df.groupby(group_cols):
        dim_label = " | ".join(str(v) for v in dim_val) if isinstance(dim_val, tuple) else str(dim_val)
        gm_metrics = _compute_group_financial_metrics(group_df, has_cost)
        rev = gm_metrics["net_revenue"]
        pct = (rev / total_revenue * 100.0) if total_revenue != 0 else 0.0

        segments.append(
            SegmentItem(
                name=dim_label,
                net_orders=gm_metrics["unique_orders"],
                net_units=gm_metrics["net_units"],
                net_revenue=rev,
                revenue_percentage=round(pct, 2),
                gross_profit=gm_metrics["gross_profit"],
                gross_margin_percentage=gm_metrics["gross_margin_percentage"],
            )
        )

    # Sort descending by net revenue and cap groups to protect context window
    segments.sort(key=lambda s: s.net_revenue, reverse=True)
    segments = segments[:100]

    output = SegmentSalesOutput(
        status="success",
        dimension=args.dimension,
        currency=getattr(dataset, "currency", "USD"),
        date_filter={"start_date": clean_start, "end_date": clean_end},
        has_cost_data=has_cost,
        profit_status=profit_status,
        segments=segments,
    )
    return output.model_dump()


def build_executive_report_sections(
    session_id: str,
    language: str = "en",
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    compare_period_a: Optional[Dict[str, str]] = None,
    compare_period_b: Optional[Dict[str, str]] = None,
) -> List[Dict[str, Any]]:
    """Builds structured, bilingual, evidence-backed executive report sections from deterministic tools."""
    ds = DatasetManager.get_dataset(session_id)
    summary = summarize_sales(SummarizeSalesInput(session_id=session_id, start_date=start_date, end_date=end_date))
    top_rev = rank_products(RankProductsInput(session_id=session_id, metric="revenue", top_n=3, start_date=start_date, end_date=end_date))
    top_prof = (
        rank_products(RankProductsInput(session_id=session_id, metric="profit", top_n=3, start_date=start_date, end_date=end_date))
        if ds.has_cost_data
        else None
    )
    cat_seg = (
        segment_sales(SegmentSalesInput(session_id=session_id, dimension="category", start_date=start_date, end_date=end_date))
        if "category" in ds.valid_df.columns
        else None
    )
    reg_seg = (
        segment_sales(SegmentSalesInput(session_id=session_id, dimension="region", start_date=start_date, end_date=end_date))
        if "region" in ds.valid_df.columns
        else None
    )

    pm = summary.get("profit_metrics", {})
    rm = summary.get("returns_metrics") or {}
    rev = summary["net_revenue"]
    units = summary["net_units"]
    orders = summary["total_orders"]
    aov = round(rev / orders, 2) if orders > 0 else None
    has_cost = bool(pm.get("available"))
    gp = pm.get("gross_profit")
    gm = pm.get("gross_margin_percentage")

    curr = getattr(ds, "currency", "USD")
    def _fmt(v: float) -> str:
        return format_currency_amount(v, curr)

    period_label = (
        f"{start_date or ds.date_range[0] or '-'} to {end_date or ds.date_range[1] or '-'}"
    )

    sections: List[Dict[str, Any]] = []

    if language == "ar":
        gp_txt = f"{_fmt(gp)} (هامش ربح إجمالي {gm}%)" if has_cost and isinstance(gp, (int, float)) else "غير متوفر (بيانات التكلفة ناقصة)"
        aov_txt = _fmt(aov) if aov is not None else "غير متاح (0 طلب)"
        sections.append({
            "heading": "الملخص التنفيذي",
            "content": (
                f"حقيقة محسوبة: خلال الفترة ({period_label})، بلغ صافي المبيعات {_fmt(rev)} ({curr}) "
                f"عبر {orders} طلبًا و{units} وحدة. متوسط قيمة الطلب: {aov_txt}. إجمالي الربح: {gp_txt}."
            ),
        })

        kpi_rows = [
            {"المؤشر": f"صافي المبيعات ({curr})", "القيمة": _fmt(rev)},
            {"المؤشر": "عدد الطلبات", "القيمة": str(orders)},
            {"المؤشر": "صافي الوحدات", "القيمة": str(units)},
            {"المؤشر": f"متوسط قيمة الطلب ({curr})", "القيمة": aov_txt},
        ]
        if has_cost and isinstance(gp, (int, float)):
            kpi_rows.append({"المؤشر": f"إجمالي الربح ({curr})", "القيمة": _fmt(gp)})
            kpi_rows.append({"المؤشر": "هامش الربح الإجمالي (%)", "القيمة": f"{gm}%"})
        sections.append({
            "heading": "المؤشرات المالية الموثقة",
            "content": f"جميع القيم أدناه مستخرجة حتميًا من أداة summarize_sales بعملة {curr}.",
            "table_data": kpi_rows,
        })

        # Products & Categories (separating Revenue vs Gross Profit)
        prod_lines: List[str] = []
        if top_rev.get("rankings"):
            r1 = top_rev["rankings"][0]
            prod_lines.append(f"الأعلى إيرادًا: {r1['product']} بإيراد {_fmt(r1['net_revenue'])} ({r1['revenue_share_percentage']}%).")
        if top_prof and top_prof.get("rankings"):
            p1 = top_prof["rankings"][0]
            prod_lines.append(f"الأعلى ربحية (إجمالي الربح): {p1['product']} بإجمالي ربح {_fmt(p1['gross_profit'])} (هامش {p1['gross_margin_percentage']}%).")
        if cat_seg and cat_seg.get("segments"):
            c1 = cat_seg["segments"][0]
            c_prof = f"، إجمالي الربح {_fmt(c1['gross_profit'])} ({c1['gross_margin_percentage']}%)" if c1.get("gross_profit") is not None else ""
            prod_lines.append(f"أعلى فئة: {c1['name']} بإيراد {_fmt(c1['net_revenue'])} ({c1['revenue_percentage']}%{c_prof}).")
        if prod_lines:
            sections.append({
                "heading": "تحليل المبيعات والمنتجات والفئات",
                "content": " ".join(prod_lines),
                "table_data": [
                    {
                        "المنتج": r["product"],
                        f"الإيراد ({curr})": _fmt(r["net_revenue"]),
                        "الحصة (%)": f"{r['revenue_share_percentage']}%",
                        f"إجمالي الربح ({curr})": _fmt(r["gross_profit"]) if r.get("gross_profit") is not None else "غير متوفر",
                    }
                    for r in top_rev.get("rankings", [])
                ],
            })

        # Period comparison if requested
        if compare_period_a and compare_period_b:
            cmp_res = compare_periods(ComparePeriodsInput(
                session_id=session_id,
                period_a=compare_period_a,
                period_b=compare_period_b,
            ))
            var = cmp_res["variance"]
            g_str = f"{var['revenue_growth_percentage']}%" if var.get("revenue_growth_percentage") is not None else var["revenue_growth_status"]
            sections.append({
                "heading": "مقارنة الفترات",
                "content": (
                    f"مقارنة {cmp_res['period_a']['label']} ({_fmt(cmp_res['period_a']['net_revenue'])}) "
                    f"مع {cmp_res['period_b']['label']} ({_fmt(cmp_res['period_b']['net_revenue'])}): "
                    f"التغير {_fmt(var['revenue_delta'])} (النمو: {g_str})."
                ),
            })

        # Returns if present
        if rm.get("return_rows_count", 0) > 0:
            aff = rm["affected_orders_count"] if rm.get("affected_orders_determinable") else "غير قابل للتحديد"
            sections.append({
                "heading": "تحليل المرتجعات",
                "content": (
                    f"سجلات المرتجعات: {rm['return_rows_count']} صف، الطلبات المتأثرة: {aff}، "
                    f"الوحدات المرتجعة: {rm['returned_units']}، قيمة المرتجعات: {_fmt(rm['returns_value'])}، "
                    f"أثرها على صافي المبيعات: {_fmt(rm['net_revenue_impact'])} (مشمول مسبقًا دون خصم مزدوج)."
                ),
            })

        # Evidence-backed recommendations
        rec_lines: List[str] = []
        if top_rev.get("rankings"):
            r1 = top_rev["rankings"][0]
            rec_lines.append(
                f"توصية 1 — الدليل: يتصدر {r1['product']} الإيرادات بقيمة {_fmt(r1['net_revenue'])} ({r1['revenue_share_percentage']}%). "
                f"الإجراء: الحفاظ على توفر هذا المنتج وإبرازه في العروض. "
                f"السبب: يمثل أكبر مساهم في المبيعات الحالية. "
                f"القيود: لا تتوفر بيانات المخزون أو تكاليف التسويق في الملف ويجب مراجعتها قبل التنفيذ."
            )
        if reg_seg and len(reg_seg.get("segments", [])) >= 2:
            low_reg = reg_seg["segments"][-1]
            rec_lines.append(
                f"توصية 2 — الدليل: سجلت منطقة {low_reg['name']} أقل إيرادات بقيمة {_fmt(low_reg['net_revenue'])} ({low_reg['revenue_percentage']}%). "
                f"الإجراء: مراجعة أداء التوزيع والطلب في {low_reg['name']}. "
                f"السبب: الفجوة الواضحة مقارنة ببقية المناطق. "
                f"القيود/افتراض: لا يحتوي الملف على أسباب انخفاض الطلب أو تكاليف الشحن المحلية."
            )
        if rec_lines:
            sections.append({
                "heading": "أهم النتائج والتوصيات",
                "content": " ".join(rec_lines),
            })

        lim_parts = [
            "الربحية المذكورة تمثل إجمالي الربح (GROSS_PROFIT_ONLY) ولا تشمل المصروفات التشغيلية أو الشحن أو الضرائب أو التسويق لعدم توفرها في الملف."
        ]
        if not has_cost:
            lim_parts.append("عمود unit_cost مفقود أو غير مكتمل؛ لذلك لم يُحسب إجمالي الربح أو الهامش.")
        sections.append({
            "heading": "حدود التحليل والبيانات الناقصة",
            "content": " ".join(lim_parts),
        })
        return sections

    # English structured executive report
    gp_txt = f"{_fmt(gp)} ({gm}% gross margin)" if has_cost and isinstance(gp, (int, float)) else "UNAVAILABLE (missing or incomplete unit_cost)"
    aov_txt = _fmt(aov) if aov is not None else "N/A (0 orders)"
    sections.append({
        "heading": "Executive Summary",
        "content": (
            f"Calculated Fact: During ({period_label}), net revenue totaled {_fmt(rev)} ({curr}) across {orders} orders and {units} units. "
            f"Average Order Value: {aov_txt}. Gross Profit: {gp_txt}."
        ),
    })

    kpi_rows = [
        {"Metric": f"Net Revenue ({curr})", "Value": _fmt(rev)},
        {"Metric": "Total Orders", "Value": str(orders)},
        {"Metric": "Net Units", "Value": str(units)},
        {"Metric": f"Average Order Value ({curr})", "Value": aov_txt},
    ]
    if has_cost and isinstance(gp, (int, float)):
        kpi_rows.append({"Metric": f"Gross Profit ({curr})", "Value": _fmt(gp)})
        kpi_rows.append({"Metric": "Gross Margin (%)", "Value": f"{gm}%"})
    sections.append({
        "heading": "Verified Financial Metrics",
        "content": f"All metrics below are deterministically computed by summarize_sales in {curr}.",
        "table_data": kpi_rows,
    })

    prod_lines = []
    if top_rev.get("rankings"):
        r1 = top_rev["rankings"][0]
        prod_lines.append(f"Top Revenue Product: {r1['product']} with {_fmt(r1['net_revenue'])} ({r1['revenue_share_percentage']}% share).")
    if top_prof and top_prof.get("rankings"):
        p1 = top_prof["rankings"][0]
        prod_lines.append(f"Top Gross Profit Product: {p1['product']} with {_fmt(p1['gross_profit'])} gross profit ({p1['gross_margin_percentage']}% margin).")
    if cat_seg and cat_seg.get("segments"):
        c1 = cat_seg["segments"][0]
        c_prof = f", Gross Profit {_fmt(c1['gross_profit'])} ({c1['gross_margin_percentage']}%)" if c1.get("gross_profit") is not None else ""
        prod_lines.append(f"Top Category: {c1['name']} with {_fmt(c1['net_revenue'])} ({c1['revenue_percentage']}%{c_prof}).")
    if prod_lines:
        sections.append({
            "heading": "Sales, Product, and Category Analysis",
            "content": " ".join(prod_lines),
            "table_data": [
                {
                    "Product": r["product"],
                    f"Net Revenue ({curr})": _fmt(r["net_revenue"]),
                    "Share (%)": f"{r['revenue_share_percentage']}%",
                    f"Gross Profit ({curr})": _fmt(r["gross_profit"]) if r.get("gross_profit") is not None else "UNAVAILABLE",
                }
                for r in top_rev.get("rankings", [])
            ],
        })

    if compare_period_a and compare_period_b:
        cmp_res = compare_periods(ComparePeriodsInput(
            session_id=session_id,
            period_a=compare_period_a,
            period_b=compare_period_b,
        ))
        var = cmp_res["variance"]
        g_str = f"{var['revenue_growth_percentage']}%" if var.get("revenue_growth_percentage") is not None else var["revenue_growth_status"]
        sections.append({
            "heading": "Period Comparison",
            "content": (
                f"Comparing {cmp_res['period_a']['label']} ({_fmt(cmp_res['period_a']['net_revenue'])}) "
                f"vs {cmp_res['period_b']['label']} ({_fmt(cmp_res['period_b']['net_revenue'])}): "
                f"Delta {_fmt(var['revenue_delta'])} (Growth: {g_str})."
            ),
        })

    if rm.get("return_rows_count", 0) > 0:
        aff = rm["affected_orders_count"] if rm.get("affected_orders_determinable") else "UNDETERMINABLE"
        sections.append({
            "heading": "Returns Analysis",
            "content": (
                f"Return rows: {rm['return_rows_count']}, Affected orders: {aff}, "
                f"Returned units: {rm['returned_units']}, Returns value: {_fmt(rm['returns_value'])}, "
                f"Net revenue impact: {_fmt(rm['net_revenue_impact'])} (already reflected in net revenue without double-deduction)."
            ),
        })

    rec_lines = []
    if top_rev.get("rankings"):
        r1 = top_rev["rankings"][0]
        rec_lines.append(
            f"Recommendation 1 — Evidence: {r1['product']} leads revenue at {_fmt(r1['net_revenue'])} ({r1['revenue_share_percentage']}% share). "
            f"Action: Prioritize availability and visibility for {r1['product']}. "
            f"Rationale: It is the largest verified revenue contributor. "
            f"Constraints: Inventory levels and marketing spend are unavailable in the CSV and must be checked separately."
        )
    if reg_seg and len(reg_seg.get("segments", [])) >= 2:
        low_reg = reg_seg["segments"][-1]
        rec_lines.append(
            f"Recommendation 2 — Evidence: {low_reg['name']} region recorded the lowest revenue at {_fmt(low_reg['net_revenue'])} ({low_reg['revenue_percentage']}% share). "
            f"Action: Audit regional demand and fulfillment coverage in {low_reg['name']}. "
            f"Rationale: Lowest observed regional share in the dataset. "
            f"Constraints/Assumption: Regional demographics and shipping costs are not present in the dataset."
        )
    if rec_lines:
        sections.append({
            "heading": "Key Findings and Recommendations",
            "content": " ".join(rec_lines),
        })

    lim_parts = [
        "Reported profit represents Gross Profit only (COGS via unit_cost); operating expenses, shipping, taxes, and marketing spend are not present in the CSV."
    ]
    if not has_cost:
        lim_parts.append("unit_cost is missing or incomplete; Gross Profit and Gross Margin are marked UNAVAILABLE.")
    sections.append({
        "heading": "Analysis Limitations and Missing Data",
        "content": " ".join(lim_parts),
    })
    return sections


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
    ds_active = None
    active_fp = None
    summary_all = None
    if DatasetManager.has_dataset(args.session_id):
        ds_active = DatasetManager.get_dataset(args.session_id)
        active_fp = ds_active.fingerprint
        summary_all = summarize_sales(SummarizeSalesInput(session_id=args.session_id))
        ground_truth_obs: List[Dict[str, Any]] = [summary_all]
        if "category" in ds_active.valid_df.columns:
            ground_truth_obs.append(segment_sales(SegmentSalesInput(session_id=args.session_id, dimension="category")))
        if "region" in ds_active.valid_df.columns:
            ground_truth_obs.append(segment_sales(SegmentSalesInput(session_id=args.session_id, dimension="region")))
        ground_truth_obs.append(rank_products(RankProductsInput(session_id=args.session_id, metric="revenue", top_n=50)))
        if ds_active.has_cost_data:
            ground_truth_obs.append(rank_products(RankProductsInput(session_id=args.session_id, metric="profit", top_n=50)))

        if args.start_date or args.end_date:
            ground_truth_obs.append(
                summarize_sales(SummarizeSalesInput(session_id=args.session_id, start_date=args.start_date, end_date=args.end_date))
            )
            ground_truth_obs.append(
                rank_products(RankProductsInput(session_id=args.session_id, metric="revenue", top_n=50, start_date=args.start_date, end_date=args.end_date))
            )
            if "category" in ds_active.valid_df.columns:
                ground_truth_obs.append(
                    segment_sales(SegmentSalesInput(session_id=args.session_id, dimension="category", start_date=args.start_date, end_date=args.end_date))
                )
            if "region" in ds_active.valid_df.columns:
                ground_truth_obs.append(
                    segment_sales(SegmentSalesInput(session_id=args.session_id, dimension="region", start_date=args.start_date, end_date=args.end_date))
                )
        if args.compare_period_a and args.compare_period_b:
            ground_truth_obs.append(
                compare_periods(ComparePeriodsInput(session_id=args.session_id, period_a=args.compare_period_a, period_b=args.compare_period_b))
            )

        text_chunks = [args.title]
        dataset_cols = ds_active.raw_df.columns.tolist()
        for section in args.sections:
            text_chunks.append(section.heading)
            text_chunks.append(section.content)
            # Check for unbacked cost claims in section narrative
            checked_sec = validate_and_ground_response(
                final_answer=section.content,
                user_query="",
                dataset_columns=dataset_cols,
                language=args.language,
                tool_calls_history=[{"tool": "obs", "status": "success", "observation": o} for o in ground_truth_obs],
                active_session_id=args.session_id,
            )
            if checked_sec != section.content and (
                "unavailable in the uploaded CSV dataset" in checked_sec
                or "غير متوفرة في الملف المرفوع" in checked_sec
                or "Contradictory financial claim blocked" in checked_sec
                or "تم حجب الادعاء المالي" in checked_sec
            ):
                return {
                    "status": "error",
                    "error_code": "UNGROUNDED_FINANCIAL_CLAIM",
                    "message": f"Report generation blocked in section '{section.heading}': {checked_sec}",
                }
            if section.table_data:
                for row_dict in section.table_data:
                    text_chunks.append(" ".join(f"{k}: {v}" for k, v in row_dict.items()))

        contradictions = find_financial_contradictions(
            "\n".join(text_chunks), ground_truth_obs, active_session_id=args.session_id
        )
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
    if not safe_title:
        safe_title = "retailmind_report"

    def _normalize_report_profit_term(text: str) -> str:
        return (
            text.replace("Net Profit", "Gross Profit")
            .replace("net profit", "gross profit")
            .replace("صافي الربح", "إجمالي الربح")
        )

    report_title = _normalize_report_profit_term(args.title)

    # Metadata for provenance
    src_ref = str(getattr(ds_active, "snapshot_path", "")) if ds_active else ""
    data_source_label = (
        ("Approved Synthetic Sample" if ("sample_data" in src_ref or getattr(ds_active, "is_synthetic", False)) else "Uploaded Store CSV")
        if ds_active
        else "Session Context"
    )
    period_label = (
        f"{args.start_date or (ds_active.date_range[0] if ds_active else '-')} to {args.end_date or (ds_active.date_range[1] if ds_active else '-')}"
    )
    cost_label = ("AVAILABLE" if (ds_active and ds_active.has_cost_data) else "UNAVAILABLE")

    unique_suffix = uuid.uuid4().hex[:6]
    if args.format == "csv":
        filename = f"{safe_title}_{timestamp_str}_{unique_suffix}.csv"
        report_path = (target_reports_dir / filename).resolve()

        output_rows: List[List[str]] = [
            ["Report Title", sanitize_cell_value(report_title)],
            ["Generated At (UTC)", datetime.now(timezone.utc).isoformat()],
            ["Session ID", sanitize_cell_value(args.session_id)],
            ["Data Source", sanitize_cell_value(data_source_label)],
            ["Period", sanitize_cell_value(period_label)],
            ["Currency", "USD"],
            ["Cost Data Status", cost_label],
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

        if ds_active and args.include_verified_appendix and summary_all:
            s_eff = (
                summarize_sales(SummarizeSalesInput(session_id=args.session_id, start_date=args.start_date, end_date=args.end_date))
                if (args.start_date or args.end_date)
                else summary_all
            )
            pm = s_eff.get("profit_metrics", {})
            csv_curr = s_eff.get("currency", getattr(ds_active, "currency", "USD"))
            output_rows.append(["Verified Appendix", "Deterministic Tool Summary"])
            output_rows.append(["Metric", "Value", "Currency/Unit"])
            output_rows.append(["Total Orders", str(s_eff["total_orders"]), "orders"])
            output_rows.append(["Net Units", str(s_eff["net_units"]), "units"])
            output_rows.append(["Net Revenue", f"{s_eff['net_revenue']:.2f}", csv_curr])
            if pm.get("available"):
                output_rows.append(["Gross Profit", f"{pm['gross_profit']:.2f}", csv_curr])
                output_rows.append(["Gross Margin", f"{pm['gross_margin_percentage']:.2f}", "%"])
            else:
                output_rows.append(["Gross Profit", "UNAVAILABLE", csv_curr])
            rm = s_eff.get("returns_metrics") or {}
            if rm.get("return_rows_count", 0) > 0:
                output_rows.append(["Return Rows", str(rm["return_rows_count"]), "rows"])
                output_rows.append(["Returned Units", str(rm["returned_units"]), "units"])
                output_rows.append(["Returns Value", f"{rm['returns_value']:.2f}", csv_curr])

        # Containment check before writing (strict is_relative_to, no prefix bypass)
        try:
            is_safe_location = report_path.is_relative_to(target_reports_dir)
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

        raw_bytes = report_path.read_bytes()
        file_bytes = len(raw_bytes)
        content_sha256 = hashlib.sha256(raw_bytes).hexdigest()

    else:
        # Markdown format
        filename = f"{safe_title}_{timestamp_str}_{unique_suffix}.md"
        report_path = (target_reports_dir / filename).resolve()

        # Containment check before writing (strict is_relative_to, no prefix bypass)
        try:
            is_safe_location = report_path.is_relative_to(target_reports_dir)
        except Exception:
            is_safe_location = False

        if not is_safe_location:
            return {
                "status": "error",
                "error_code": "UNAUTHORIZED_OUTPUT_PATH",
                "message": f"Export rejected: report path '{report_path}' is outside approved reports directory '{target_reports_dir}'.",
            }

        md_curr = getattr(ds_active, "currency", "USD") if ds_active else "USD"
        content_lines = [
            f"# {report_title}",
            f"*Generated on: {datetime.now(timezone.utc).isoformat()} (UTC)*",
            f"*Session: {args.session_id} | Data Source: {data_source_label} | Period: {period_label} | Currency: {md_curr} | Cost Data: {cost_label}*",
            "",
        ]

        for section in args.sections:
            content_lines.append(f"## {_normalize_report_profit_term(section.heading)}")
            content_lines.append(_normalize_report_profit_term(section.content))
            content_lines.append("")
            if section.table_data:
                headers = list(section.table_data[0].keys())
                content_lines.append("| " + " | ".join(headers) + " |")
                content_lines.append("| " + " | ".join(["---"] * len(headers)) + " |")
                for r in section.table_data:
                    content_lines.append("| " + " | ".join(str(r.get(h, "")) for h in headers) + " |")
                content_lines.append("")

        if ds_active and args.include_verified_appendix and summary_all:
            s_eff = (
                summarize_sales(SummarizeSalesInput(session_id=args.session_id, start_date=args.start_date, end_date=args.end_date))
                if (args.start_date or args.end_date)
                else summary_all
            )
            pm = s_eff.get("profit_metrics", {})
            rm = s_eff.get("returns_metrics") or {}
            app_curr = s_eff.get("currency", getattr(ds_active, "currency", "USD"))
            app_heading = "ملحق البيانات الموثقة" if args.language == "ar" else "Verified Dataset Appendix"
            gp_disp = f"{format_currency_amount(pm['gross_profit'], app_curr)} ({pm['gross_margin_percentage']}%)" if pm.get("available") else "UNAVAILABLE"
            content_lines.extend([
                f"## {app_heading}",
                f"- **Net Revenue:** {format_currency_amount(s_eff['net_revenue'], app_curr)} ({app_curr}) | **Orders:** {s_eff['total_orders']} | **Net Units:** {s_eff['net_units']}",
                f"- **Gross Profit (Gross Only):** {gp_disp}",
            ])
            if rm.get("return_rows_count", 0) > 0:
                content_lines.append(
                    f"- **Returns:** {rm['return_rows_count']} rows, {rm['returned_units']} units, "
                    f"{format_currency_amount(rm['returns_value'], app_curr)} value (Net impact: {format_currency_amount(rm['net_revenue_impact'], app_curr)})"
                )
            content_lines.append("")

        full_text = "\n".join(content_lines)
        raw_bytes = full_text.encode("utf-8")
        report_path.write_bytes(raw_bytes)
        file_bytes = len(raw_bytes)
        content_sha256 = hashlib.sha256(raw_bytes).hexdigest()

    try:
        output_file_path = str(report_path.relative_to(settings.workspace_root.resolve()))
    except ValueError:
        output_file_path = str(report_path)

    return GenerateReportOutput(
        status="success",
        file_path=output_file_path,
        file_size_bytes=file_bytes,
        content_sha256=content_sha256,
        dataset_fingerprint=active_fp,
        format=args.format,
        created_at=datetime.now(timezone.utc).isoformat(),
        approval_status="APPROVED",
    ).model_dump()


def _coerce_numeric_series(series: pd.Series) -> pd.Series:
    """Coerces a DataFrame column to numeric using Arabic/English number normalization."""
    if pd.api.types.is_numeric_dtype(series):
        return pd.to_numeric(series, errors="coerce")
    return pd.to_numeric(series.astype(str).map(normalize_numeric_string), errors="coerce")


def _apply_analyze_filters(df: pd.DataFrame, filters: Optional[List[FilterCondition]]) -> pd.DataFrame:
    """Applies validated AND filter conditions safely without eval/SQL."""
    if not filters:
        return df
    out = df
    for cond in filters:
        col = cond.column
        if col not in out.columns:
            raise ValueError(f"Filter column '{col}' not found in dataset.")
        if classify_column_sensitivity(col):
            raise ValueError(f"Cannot filter on sensitive column '{col}'.")
        op = cond.op
        val = cond.value
        series = out[col]

        if op in ("gt", "gte", "lt", "lte"):
            num_s = _coerce_numeric_series(series)
            try:
                num_v = float(normalize_numeric_string(str(val)))
            except ValueError as exc:
                raise ValueError(f"Filter value '{val}' for '{col}' ({op}) must be numeric.") from exc
            if op == "gt":
                out = out[num_s > num_v]
            elif op == "gte":
                out = out[num_s >= num_v]
            elif op == "lt":
                out = out[num_s < num_v]
            elif op == "lte":
                out = out[num_s <= num_v]
        elif op == "eq":
            if pd.api.types.is_numeric_dtype(series):
                try:
                    num_v = float(normalize_numeric_string(str(val)))
                    out = out[series == num_v]
                    continue
                except ValueError:
                    pass
            out = out[series.astype(str).str.strip().str.lower() == str(val).strip().lower()]
        elif op == "ne":
            out = out[series.astype(str).str.strip().str.lower() != str(val).strip().lower()]
        elif op == "contains":
            out = out[series.astype(str).str.contains(str(val), case=False, na=False, regex=False)]
        elif op == "in":
            vals = val if isinstance(val, list) else [val]
            norm_vals = {str(v).strip().lower() for v in vals}
            out = out[series.astype(str).str.strip().str.lower().isin(norm_vals)]
    return out


def _aggregate_frame(
    df: pd.DataFrame,
    group_by: List[str],
    aggregations: List[AggregationSpec],
    has_cost_data: bool,
    derived_metrics: Optional[List[str]] = None,
) -> tuple[List[Dict[str, Any]], int, bool]:
    """Computes deterministic aggregations on a filtered DataFrame with strict group caps."""
    if len(df) == 0:
        return [], 0, False

    sum_cols = {spec.column for spec in aggregations if spec.func == "sum"}
    auto_include_margin = has_cost_data and ("line_revenue" in sum_cols) and ("line_profit" in sum_cols)
    requested_derived = list(dict.fromkeys(derived_metrics or []))
    if auto_include_margin and "gross_margin_percentage" not in requested_derived:
        requested_derived.append("gross_margin_percentage")

    def _compute_single_group(sub_df: pd.DataFrame) -> Dict[str, Any]:
        row_out: Dict[str, Any] = {}
        for spec in aggregations:
            col = spec.column
            func = spec.func
            alias = spec.alias or f"{func}_{'rows' if col == '*' else col}"
            if func == "count":
                if col == "*":
                    row_out[alias] = int(len(sub_df))
                else:
                    clean_s = sub_df[col].replace({"": np.nan, "nan": np.nan, "None": np.nan, "null": np.nan})
                    row_out[alias] = int(clean_s.notna().sum())
            elif func == "distinct_count":
                if col == "*":
                    row_out[alias] = int(len(sub_df.drop_duplicates()))
                elif col == "order_id":
                    row_out[alias] = count_distinct_orders(sub_df)
                else:
                    clean_s = sub_df[col].replace({"": np.nan, "nan": np.nan, "None": np.nan, "null": np.nan}).dropna()
                    row_out[alias] = int(clean_s.nunique())
            else:
                if col == "line_profit" and not has_cost_data:
                    raise ValueError("PROFIT_UNAVAILABLE: Cannot aggregate 'line_profit' because unit_cost is missing or incomplete.")
                num_s = _coerce_numeric_series(sub_df[col]).dropna()
                if len(num_s) == 0:
                    row_out[alias] = None
                elif func == "sum":
                    row_out[alias] = round(float(num_s.sum()), 4)
                elif func == "mean":
                    row_out[alias] = round(float(num_s.mean()), 4)
                elif func == "min":
                    row_out[alias] = round(float(num_s.min()), 4)
                elif func == "max":
                    row_out[alias] = round(float(num_s.max()), 4)
        if requested_derived:
            gf = _compute_group_financial_metrics(sub_df, has_cost_data)
            for dm in requested_derived:
                if dm in gf and dm not in row_out:
                    row_out[dm] = gf[dm]
        return row_out

    if not group_by:
        return [_compute_single_group(df)], 1, False

    grouped = df.groupby(group_by, dropna=False)
    total_groups = int(grouped.ngroups)
    rows: List[Dict[str, Any]] = []
    for idx, (g_key, g_df) in enumerate(grouped):
        if idx >= 500:
            # Hard safety cap before sorting to prevent OOM/timeout on high-cardinality keys
            break
        item: Dict[str, Any] = {}
        if len(group_by) == 1:
            val = g_key[0] if isinstance(g_key, tuple) else g_key
            item[group_by[0]] = str(val)
        else:
            for col_name, val in zip(group_by, g_key):
                item[col_name] = str(val)
        item.update(_compute_single_group(g_df))
        rows.append(item)

    return rows, total_groups, total_groups > 500


def analyze_data(args: AnalyzeDataInput) -> Dict[str, Any]:
    """Dynamic, safe, session-bound analytical query tool supporting extra columns, multi-grouping, filters, and period comparison."""
    dataset = DatasetManager.get_dataset(args.session_id)
    df = dataset.valid_df.copy()

    group_by = list(args.group_by or [])
    if len(group_by) > 3:
        raise ValueError("group_by supports at most 3 columns.")
    for g_col in group_by:
        if g_col not in df.columns:
            raise ValueError(f"Group column '{g_col}' not present in dataset columns.")
        if classify_column_sensitivity(g_col):
            raise ValueError(f"Cannot group by sensitive column '{g_col}'.")

    for spec in args.aggregations:
        if spec.column in ("line_profit", "profit") and not dataset.has_cost_data:
            raise ValueError("PROFIT_UNAVAILABLE: unit_cost is missing or incomplete.")
        if spec.column != "*" and spec.column not in df.columns:
            raise ValueError(f"Aggregation column '{spec.column}' not present in dataset columns.")
        if spec.column != "*" and classify_column_sensitivity(spec.column):
            raise ValueError(f"Cannot aggregate sensitive column '{spec.column}'.")
        if spec.func == "sum" and spec.column != "*":
            norm_col = normalize_header_token(spec.column)
            non_additive_exact = {"unit_price", "unit_cost", "order_id", "invoice_id", "receipt_id", "transaction_id", "id", "sku"}
            non_additive_suffixes = ("_rate", "_pct", "_percentage", "_margin", "_ratio", "_id")
            non_additive_ar = ("سعر_الوحده", "تكلفه_الوحده", "نسبه", "معدل", "هامش")
            if (
                norm_col in non_additive_exact
                or norm_col.endswith(non_additive_suffixes)
                or any(tok in norm_col for tok in non_additive_ar)
            ):
                raise ValueError(
                    f"INVALID_ARGUMENTS: Column '{spec.column}' is non-additive and cannot be summed (use mean, min, max, or distinct_count)."
                )
        if spec.func in ("sum", "mean", "min", "max") and spec.column != "*":
            if len(df) > 0:
                num_check = _coerce_numeric_series(df[spec.column]).dropna()
                if len(num_check) == 0:
                    raise ValueError(f"Column '{spec.column}' is non-numeric and cannot use '{spec.func}'.")

    df_filtered = _apply_analyze_filters(df, args.filters)
    df_filtered, clean_start, clean_end = _validate_and_filter_dates(df_filtered, args.start_date, args.end_date)

    rows, total_groups, pre_truncated = _aggregate_frame(
        df_filtered, group_by, args.aggregations, dataset.has_cost_data, derived_metrics=args.derived_metrics
    )

    if args.sort_by and rows:
        if args.sort_by not in rows[0]:
            raise ValueError(f"sort_by field '{args.sort_by}' not present in aggregation output.")
        rows.sort(
            key=lambda r: (r.get(args.sort_by) is None, r.get(args.sort_by) if r.get(args.sort_by) is not None else 0),
            reverse=args.descending,
        )
    elif rows and not args.sort_by:
        # Sort by first numeric aggregation alias descending by default
        first_alias = args.aggregations[0].alias or f"{args.aggregations[0].func}_{'rows' if args.aggregations[0].column == '*' else args.aggregations[0].column}"
        if first_alias in rows[0] and isinstance(rows[0].get(first_alias), (int, float)):
            rows.sort(key=lambda r: (r.get(first_alias) is None, r.get(first_alias) or 0), reverse=args.descending)

    limit = min(args.limit, 100)
    truncated = pre_truncated or len(rows) > limit
    rows = rows[:limit]

    period_comparison = None
    if args.compare_period_a and args.compare_period_b:
        df_a, a_s, a_e = _validate_and_filter_dates(
            _apply_analyze_filters(df, args.filters),
            args.compare_period_a.start_date,
            args.compare_period_a.end_date,
        )
        df_b, b_s, b_e = _validate_and_filter_dates(
            _apply_analyze_filters(df, args.filters),
            args.compare_period_b.start_date,
            args.compare_period_b.end_date,
        )
        res_a, _, _ = _aggregate_frame(df_a, group_by, args.aggregations, dataset.has_cost_data, derived_metrics=args.derived_metrics)
        res_b, _, _ = _aggregate_frame(df_b, group_by, args.aggregations, dataset.has_cost_data, derived_metrics=args.derived_metrics)
        period_comparison = {
            "period_a": {"label": getattr(args.compare_period_a, "label", None) or f"{a_s}..{a_e}", "start_date": a_s, "end_date": a_e, "results": res_a[:limit]},
            "period_b": {"label": getattr(args.compare_period_b, "label", None) or f"{b_s}..{b_e}", "start_date": b_s, "end_date": b_e, "results": res_b[:limit]},
        }

    notes: List[str] = []
    if "order_id" in df_filtered.columns and len(df_filtered) > 0:
        distinct_orders = count_distinct_orders(df_filtered)
        if len(df_filtered) > distinct_orders:
            notes.append(
                f"Multi-item orders present ({len(df_filtered)} line items across {distinct_orders} distinct orders); "
                "line-level sums are exact, and order-level counts should use distinct_count on order_id."
            )
    if truncated:
        notes.append(f"Results capped at {limit} of {total_groups} groups.")

    if not dataset.has_cost_data and any(m in (args.derived_metrics or []) for m in ("gross_profit", "gross_margin_percentage")):
        notes.append("PROFIT_UNAVAILABLE: unit_cost is missing or incomplete; gross_profit and gross_margin_percentage are UNAVAILABLE.")
    if any(r.get("gross_margin_percentage") is None and r.get("net_revenue") is not None and r.get("net_revenue") < 0 for r in rows):
        notes.append("Gross margin percentage is omitted (null) for groups with negative net revenue (net returns).")

    returns_metrics = _compute_returns_metrics(df_filtered) if (not group_by and len(df_filtered) > 0) else None

    return AnalyzeDataOutput(
        status="success",
        dataset_fingerprint=dataset.fingerprint,
        currency=getattr(dataset, "currency", "USD"),
        row_count_matched=int(len(df_filtered)),
        total_groups=total_groups,
        truncated=truncated,
        group_by=group_by,
        date_filter={"start_date": clean_start, "end_date": clean_end},
        filters=[{"column": f.column, "op": f.op, "value": f.value} for f in (args.filters or [])],
        results=rows,
        returns_metrics=returns_metrics,
        period_comparison=period_comparison,
        has_cost_data=bool(dataset.has_cost_data),
        profit_status="AVAILABLE" if dataset.has_cost_data else "UNAVAILABLE",
        notes=notes,
    ).model_dump()
