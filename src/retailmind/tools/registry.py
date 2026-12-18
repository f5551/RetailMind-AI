"""RetailMind AI — Tool Registry and Gemini Tool Conversion Engine."""

from typing import Any, Callable, Dict, List, Optional
from pydantic import ValidationError

from src.retailmind.tools.implementations import (
    analyze_data,
    compare_periods,
    detect_anomalies,
    generate_report,
    inspect_dataset,
    rank_products,
    segment_sales,
    summarize_sales,
    validate_dataset,
)
from src.retailmind.tools.schemas import (
    AnalyzeDataInput,
    ComparePeriodsInput,
    DetectAnomaliesInput,
    GenerateReportInput,
    InspectDatasetInput,
    RankProductsInput,
    SegmentSalesInput,
    SummarizeSalesInput,
    ValidateDatasetInput,
)

TOOL_REGISTRY: Dict[str, Dict[str, Any]] = {
    "inspect_dataset": {
        "function": inspect_dataset,
        "schema": InspectDatasetInput,
        "description": "Returns row count, column inventory, detected types, date range, and preview sample rows.",
        "permission": "read_only",
    },
    "validate_dataset": {
        "function": validate_dataset,
        "schema": ValidateDatasetInput,
        "description": "Audits CSV data against contract rules, returns quarantined rows count, issues, and profit availability.",
        "permission": "read_only",
    },
    "summarize_sales": {
        "function": summarize_sales,
        "schema": SummarizeSalesInput,
        "description": "Calculates total orders, net units sold, net revenue, and profit/margin (if unit cost available).",
        "permission": "read_only",
    },
    "rank_products": {
        "function": rank_products,
        "schema": RankProductsInput,
        "description": "Ranks top or bottom products by revenue, units sold, or profit with revenue share percentages.",
        "permission": "read_only",
    },
    "compare_periods": {
        "function": compare_periods,
        "schema": ComparePeriodsInput,
        "description": "Compares revenue and units between two date windows (Period A vs Period B) with growth deltas.",
        "permission": "read_only",
    },
    "detect_anomalies": {
        "function": detect_anomalies,
        "schema": DetectAnomaliesInput,
        "description": "Identifies statistical outlier sales transactions using Z-score or IQR thresholds.",
        "permission": "read_only",
    },
    "segment_sales": {
        "function": segment_sales,
        "schema": SegmentSalesInput,
        "description": "Segments sales volume and net revenue across any non-sensitive dataset dimension.",
        "permission": "read_only",
    },
    "analyze_data": {
        "function": analyze_data,
        "schema": AnalyzeDataInput,
        "description": "Runs safe dynamic filtering, multi-column grouping, aggregations (sum, mean, min, max, count, distinct_count), sorting, and period comparisons on any dataset column.",
        "permission": "read_only",
    },
    "generate_report": {
        "function": generate_report,
        "schema": GenerateReportInput,
        "description": "WRITE ACTION (approval required): Writes a formatted executive markdown report to disk in reports/.",
        "permission": "write_approval_required",
    },
}


def dispatch_tool_call(
    tool_name: str,
    arguments: Dict[str, Any],
    is_approved: bool = False,
    caller_user_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Deterministically validates and executes a tool call."""
    if tool_name not in TOOL_REGISTRY:
        return {
            "status": "error",
            "error_code": "UNKNOWN_TOOL",
            "message": f"Tool '{tool_name}' is not an authorized tool. Allowed tools: {list(TOOL_REGISTRY.keys())}",
        }

    # Enforce tenant session ownership if caller_user_id is passed or in arguments
    effective_caller = caller_user_id or arguments.get("caller_user_id")
    target_session = arguments.get("session_id")
    if effective_caller and target_session:
        from src.retailmind.data.loader import DatasetManager
        owner = DatasetManager.get_session_owner(target_session)
        if owner is not None and owner != effective_caller:
            return {
                "status": "error",
                "error_code": "PERMISSION_DENIED",
                "message": f"PERMISSION_DENIED: Access to session '{target_session}' is not authorized for caller '{effective_caller}'.",
            }

    # Clean internal transport fields before Pydantic schema validation
    clean_args = {k: v for k, v in arguments.items() if k not in ("caller_user_id", "auth_ticket")}

    meta = TOOL_REGISTRY[tool_name]
    schema_cls = meta["schema"]
    func: Callable = meta["function"]

    try:
        validated_input = schema_cls.model_validate(clean_args)
    except ValidationError as ve:
        return {
            "status": "error",
            "error_code": "INVALID_ARGUMENTS",
            "message": f"Validation failed for tool '{tool_name}' arguments.",
            "details": ve.errors(),
        }

    try:
        if tool_name == "generate_report":
            return func(validated_input, is_approved=is_approved)
        return func(validated_input)
    except ValueError as exc:
        msg = str(exc)
        low_msg = msg.lower()
        is_invalid_arg = any(
            kw in low_msg
            for kw in (
                "not present in dataset",
                "not found in dataset",
                "sensitive column",
                "cannot aggregate",
                "non-numeric",
                "invalid_arguments",
                "at most 3 columns",
            )
        )
        return {
            "status": "error",
            "error_code": "INVALID_ARGUMENTS" if is_invalid_arg else "TOOL_EXECUTION_EXCEPTION",
            "message": f"Exception raised during '{tool_name}' execution: {msg}",
        }
    except Exception as exc:
        return {
            "status": "error",
            "error_code": "TOOL_EXECUTION_EXCEPTION",
            "message": f"Exception raised during '{tool_name}' execution: {str(exc)}",
        }


def get_gemini_tool_declarations() -> List[Dict[str, Any]]:
    """Returns validated Google Gemini FunctionDeclaration dictionaries for all 8 tools."""
    return [
        {
            "name": "inspect_dataset",
            "description": "Returns row count, column inventory, detected types, date range, and preview sample rows.",
            "parameters": {
                "type": "OBJECT",
                "properties": {
                    "session_id": {"type": "STRING", "description": "Active session identifier."},
                    "sample_size": {"type": "INTEGER", "description": "Number of preview sample rows to return."},
                },
                "required": ["session_id"],
            },
        },
        {
            "name": "validate_dataset",
            "description": "Audits CSV data against contract rules, returns quarantined rows count, issues, and profit availability.",
            "parameters": {
                "type": "OBJECT",
                "properties": {
                    "session_id": {"type": "STRING", "description": "Active session identifier."},
                },
                "required": ["session_id"],
            },
        },
        {
            "name": "summarize_sales",
            "description": "Calculates total orders, net units sold, net revenue, and profit/margin (if unit cost available).",
            "parameters": {
                "type": "OBJECT",
                "properties": {
                    "session_id": {"type": "STRING", "description": "Active session identifier."},
                    "start_date": {"type": "STRING", "description": "Optional ISO start date filter (YYYY-MM-DD)."},
                    "end_date": {"type": "STRING", "description": "Optional ISO end date filter (YYYY-MM-DD)."},
                    "group_by": {
                        "type": "STRING",
                        "description": "Optional grouping dimension (any non-sensitive dataset column).",
                    },
                },
                "required": ["session_id"],
            },
        },
        {
            "name": "rank_products",
            "description": "Ranks top or bottom products by revenue, units sold, or profit with revenue share percentages and optional date filtering.",
            "parameters": {
                "type": "OBJECT",
                "properties": {
                    "session_id": {"type": "STRING", "description": "Active session identifier."},
                    "metric": {
                        "type": "STRING",
                        "enum": ["revenue", "units", "profit"],
                        "description": "Ranking metric.",
                    },
                    "top_n": {"type": "INTEGER", "description": "Number of top products to return."},
                    "ascending": {"type": "BOOLEAN", "description": "True for lowest/bottom, False for highest/top."},
                    "start_date": {"type": "STRING", "description": "Optional ISO start date filter (YYYY-MM-DD)."},
                    "end_date": {"type": "STRING", "description": "Optional ISO end date filter (YYYY-MM-DD)."},
                },
                "required": ["session_id"],
            },
        },
        {
            "name": "compare_periods",
            "description": "Compares revenue and units between two date windows (Period A vs Period B) with growth deltas.",
            "parameters": {
                "type": "OBJECT",
                "properties": {
                    "session_id": {"type": "STRING", "description": "Active session identifier."},
                    "period_a": {
                        "type": "OBJECT",
                        "description": "Baseline period A window.",
                        "properties": {
                            "start_date": {"type": "STRING", "description": "Start date (YYYY-MM-DD)."},
                            "end_date": {"type": "STRING", "description": "End date (YYYY-MM-DD)."},
                        },
                        "required": ["start_date", "end_date"],
                    },
                    "period_b": {
                        "type": "OBJECT",
                        "description": "Comparison period B window.",
                        "properties": {
                            "start_date": {"type": "STRING", "description": "Start date (YYYY-MM-DD)."},
                            "end_date": {"type": "STRING", "description": "End date (YYYY-MM-DD)."},
                        },
                        "required": ["start_date", "end_date"],
                    },
                },
                "required": ["session_id", "period_a", "period_b"],
            },
        },
        {
            "name": "detect_anomalies",
            "description": "Identifies statistical outlier sales transactions using Z-score or IQR thresholds.",
            "parameters": {
                "type": "OBJECT",
                "properties": {
                    "session_id": {"type": "STRING", "description": "Active session identifier."},
                    "column": {
                        "type": "STRING",
                        "description": "Numeric column or 'revenue' to inspect for outliers.",
                    },
                    "method": {
                        "type": "STRING",
                        "enum": ["zscore", "iqr"],
                        "description": "Outlier detection algorithm.",
                    },
                    "threshold": {"type": "NUMBER", "description": "Statistical threshold sensitivity."},
                },
                "required": ["session_id"],
            },
        },
        {
            "name": "segment_sales",
            "description": "Segments sales volume, net revenue, and gross profit (if unit cost available) across dimensions like category or region with optional date filtering.",
            "parameters": {
                "type": "OBJECT",
                "properties": {
                    "session_id": {"type": "STRING", "description": "Active session identifier."},
                    "dimension": {
                        "type": "STRING",
                        "description": "Primary segment dimension (any non-sensitive dataset column).",
                    },
                    "secondary_dimension": {
                        "type": "STRING",
                        "description": "Optional secondary dimension (any non-sensitive dataset column).",
                    },
                    "start_date": {"type": "STRING", "description": "Optional ISO start date filter (YYYY-MM-DD)."},
                    "end_date": {"type": "STRING", "description": "Optional ISO end date filter (YYYY-MM-DD)."},
                },
                "required": ["session_id", "dimension"],
            },
        },
        {
            "name": "analyze_data",
            "description": "Dynamic analytical query tool supporting multi-condition filters, multi-column grouping, aggregations (sum, mean, min, max, count, distinct_count), sorting, and period comparisons on extra columns.",
            "parameters": {
                "type": "OBJECT",
                "properties": {
                    "session_id": {"type": "STRING", "description": "Active session identifier."},
                    "filters": {
                        "type": "ARRAY",
                        "description": "Optional AND filter conditions.",
                        "items": {
                            "type": "OBJECT",
                            "properties": {
                                "column": {"type": "STRING", "description": "Column name."},
                                "op": {
                                    "type": "STRING",
                                    "enum": ["eq", "ne", "gt", "gte", "lt", "lte", "contains", "in"],
                                    "description": "Comparison operator.",
                                },
                                "value": {"type": "STRING", "description": "Filter value."},
                            },
                            "required": ["column", "op", "value"],
                        },
                    },
                    "group_by": {
                        "type": "ARRAY",
                        "description": "Optional 1-3 non-sensitive columns to group by.",
                        "items": {"type": "STRING"},
                    },
                    "aggregations": {
                        "type": "ARRAY",
                        "description": "Aggregations to compute.",
                        "items": {
                            "type": "OBJECT",
                            "properties": {
                                "column": {"type": "STRING", "description": "Column name or '*'."},
                                "func": {
                                    "type": "STRING",
                                    "enum": ["sum", "mean", "min", "max", "count", "distinct_count"],
                                    "description": "Aggregation function.",
                                },
                                "alias": {"type": "STRING", "description": "Optional output alias."},
                            },
                            "required": ["column", "func"],
                        },
                    },
                    "start_date": {"type": "STRING", "description": "Optional ISO start date filter (YYYY-MM-DD)."},
                    "end_date": {"type": "STRING", "description": "Optional ISO end date filter (YYYY-MM-DD)."},
                    "sort_by": {"type": "STRING", "description": "Optional field/alias to sort by."},
                    "descending": {"type": "BOOLEAN", "description": "Sort descending (default True)."},
                    "limit": {"type": "INTEGER", "description": "Max groups/rows to return (up to 100)."},
                },
                "required": ["session_id", "aggregations"],
            },
        },
        {
            "name": "generate_report",
            "description": "WRITE ACTION (approval required): Writes a formatted executive markdown report to disk in reports/.",
            "parameters": {
                "type": "OBJECT",
                "properties": {
                    "session_id": {"type": "STRING", "description": "Active session identifier."},
                    "title": {"type": "STRING", "description": "Executive report title."},
                    "sections": {
                        "type": "ARRAY",
                        "description": "Report content sections.",
                        "items": {
                            "type": "OBJECT",
                            "properties": {
                                "heading": {"type": "STRING", "description": "Section heading."},
                                "content": {"type": "STRING", "description": "Section narrative content."},
                            },
                            "required": ["heading", "content"],
                        },
                    },
                    "format": {
                        "type": "STRING",
                        "enum": ["markdown", "csv"],
                        "description": "Report output format.",
                    },
                    "approval_token": {
                        "type": "STRING",
                        "description": "One-time session confirmation authorization token.",
                    },
                    "start_date": {"type": "STRING", "description": "Optional ISO start date filter (YYYY-MM-DD)."},
                    "end_date": {"type": "STRING", "description": "Optional ISO end date filter (YYYY-MM-DD)."},
                    "language": {"type": "STRING", "enum": ["en", "ar"], "description": "Report language ('en' or 'ar')."},
                },
                "required": ["session_id", "title", "sections"],
            },
        },
    ]
