"""RetailMind AI — Pydantic Schemas for 8 MCP Analytical Tools."""

from typing import Any, Dict, List, Literal, Optional
from pydantic import BaseModel, Field


# ------------------------------------------------------------------------------
# 1. inspect_dataset
# ------------------------------------------------------------------------------
class InspectDatasetInput(BaseModel):
    session_id: str = Field(..., description="Active session or user identifier mapping to uploaded dataset.")
    sample_size: int = Field(3, ge=1, le=10, description="Number of sample preview rows to return.")
    column_offset: int = Field(0, ge=0, description="Zero-based offset for batched column profiling on wide datasets.")
    column_limit: int = Field(25, ge=1, le=100, description="Maximum number of columns to profile in this batch.")


class InspectDatasetOutput(BaseModel):
    status: str = "success"
    total_rows: int
    total_columns: int = 0
    returned_columns_range: str = "0..0"
    has_more_columns: bool = False
    columns: List[str]
    detected_types: Dict[str, str]
    column_profiles: Dict[str, Dict[str, Any]] = Field(default_factory=dict)
    dimensions: List[str] = Field(default_factory=list)
    metrics: List[str] = Field(default_factory=list)
    date_columns: List[str] = Field(default_factory=list)
    sensitive_columns: List[str] = Field(default_factory=list)
    currency: str = "USD"
    column_mapping: Dict[str, str] = Field(default_factory=dict)
    available_analyses: List[str] = Field(default_factory=list)
    missing_optional_fields: List[str] = Field(default_factory=list)
    date_range: Dict[str, Optional[str]]
    sample_rows: List[Dict[str, Any]]


# ------------------------------------------------------------------------------
# 2. validate_dataset
# ------------------------------------------------------------------------------
class ValidateDatasetInput(BaseModel):
    session_id: str = Field(..., description="Active session identifier.")


class ValidationIssueItem(BaseModel):
    row_index: int
    issue_type: str
    column: str
    details: str


class ValidateDatasetOutput(BaseModel):
    status: str = "success"
    is_valid: bool
    total_rows: int
    valid_rows: int
    quarantined_rows: int
    has_cost_data: bool
    duplicate_rows_count: int
    issues_detected: List[ValidationIssueItem]


# ------------------------------------------------------------------------------
# 3. summarize_sales
# ------------------------------------------------------------------------------
class SummarizeSalesInput(BaseModel):
    session_id: str = Field(..., description="Active session identifier.")
    start_date: Optional[str] = Field(None, description="Optional ISO start date filter (YYYY-MM-DD).")
    end_date: Optional[str] = Field(None, description="Optional ISO end date filter (YYYY-MM-DD).")
    group_by: Optional[str] = Field(None, description="Optional grouping dimension (any non-sensitive dataset column).")


class GroupSummary(BaseModel):
    group_name: str
    net_units: float
    net_revenue: float
    gross_profit: Optional[Any] = None
    gross_margin_percentage: Optional[Any] = None
    net_profit: Optional[Any] = None


class SummarizeSalesOutput(BaseModel):
    status: str = "success"
    date_filter: Dict[str, Optional[str]]
    total_orders: int
    net_units: float
    net_revenue: float
    currency: str = "USD"
    profit_metrics: Dict[str, Any]
    returns_metrics: Optional[Dict[str, Any]] = None
    groups: Optional[List[GroupSummary]] = None


# ------------------------------------------------------------------------------
# 4. rank_products
# ------------------------------------------------------------------------------
class RankProductsInput(BaseModel):
    session_id: str = Field(..., description="Active session identifier.")
    metric: Literal["revenue", "units", "profit"] = Field("revenue", description="Ranking metric.")
    top_n: int = Field(5, ge=1, le=50, description="Number of top products to return.")
    ascending: bool = Field(False, description="True for lowest, False for highest.")
    start_date: Optional[str] = Field(None, description="Optional ISO start date filter (YYYY-MM-DD).")
    end_date: Optional[str] = Field(None, description="Optional ISO end date filter (YYYY-MM-DD).")


class ProductRankItem(BaseModel):
    rank: int
    product: str
    category: Optional[str] = None
    units: float
    net_revenue: float
    gross_profit: Optional[Any] = None
    gross_margin_percentage: Optional[Any] = None
    net_profit: Optional[Any] = None
    revenue_share_percentage: float


class RankProductsOutput(BaseModel):
    status: str = "success"
    metric: str
    order: str
    currency: str = "USD"
    date_filter: Optional[Dict[str, Optional[str]]] = None
    rankings: List[ProductRankItem]


# ------------------------------------------------------------------------------
# 5. compare_periods
# ------------------------------------------------------------------------------
class PeriodWindow(BaseModel):
    start_date: str = Field(..., description="Start date (YYYY-MM-DD).")
    end_date: str = Field(..., description="End date (YYYY-MM-DD).")


class ComparePeriodsInput(BaseModel):
    session_id: str = Field(..., description="Active session identifier.")
    period_a: PeriodWindow = Field(..., description="Baseline period A window.")
    period_b: PeriodWindow = Field(..., description="Comparison period B window.")


class ComparePeriodsOutput(BaseModel):
    status: str = "success"
    currency: str = "USD"
    period_a: Dict[str, Any]
    period_b: Dict[str, Any]
    variance: Dict[str, Any]


# ------------------------------------------------------------------------------
# 6. detect_anomalies
# ------------------------------------------------------------------------------
class DetectAnomaliesInput(BaseModel):
    session_id: str = Field(..., description="Active session identifier.")
    column: str = Field("revenue", description="Numeric column or 'revenue' to inspect for anomalies.")
    method: Literal["zscore", "iqr"] = Field("zscore", description="Anomaly detection algorithm.")
    threshold: float = Field(2.5, ge=0.1, le=10.0, description="Outlier sensitivity threshold.")


class AnomalyItem(BaseModel):
    order_id: Optional[str]
    date: str
    product: str
    value: float
    score: float
    description: str


class DetectAnomaliesOutput(BaseModel):
    status: str = "success"
    method_used: str
    column_analyzed: str
    anomalies_count: int
    anomalies: List[AnomalyItem]


# ------------------------------------------------------------------------------
# 7. segment_sales
# ------------------------------------------------------------------------------
class SegmentSalesInput(BaseModel):
    session_id: str = Field(..., description="Active session identifier.")
    dimension: str = Field(..., description="Primary segment dimension (any non-sensitive dataset column).")
    secondary_dimension: Optional[str] = Field(None, description="Optional secondary sub-dimension.")
    start_date: Optional[str] = Field(None, description="Optional ISO start date filter (YYYY-MM-DD).")
    end_date: Optional[str] = Field(None, description="Optional ISO end date filter (YYYY-MM-DD).")


class SegmentItem(BaseModel):
    name: str
    net_orders: int
    net_units: float
    net_revenue: float
    revenue_percentage: float
    gross_profit: Optional[Any] = None
    gross_margin_percentage: Optional[Any] = None


class SegmentSalesOutput(BaseModel):
    status: str = "success"
    dimension: str
    currency: str = "USD"
    date_filter: Optional[Dict[str, Optional[str]]] = None
    has_cost_data: bool = False
    profit_status: str = "UNAVAILABLE"
    segments: List[SegmentItem]


# ------------------------------------------------------------------------------
# 8. generate_report (WRITE ACTION; approval required)
# ------------------------------------------------------------------------------
class ReportSectionItem(BaseModel):
    heading: str
    content: str
    table_data: Optional[List[Dict[str, Any]]] = None


class GenerateReportInput(BaseModel):
    session_id: str = Field(..., description="Active session identifier.")
    title: str = Field(..., description="Executive report title.")
    sections: List[ReportSectionItem] = Field(..., description="Report content sections.")
    format: Literal["markdown", "csv"] = Field("markdown", description="Report output format.")
    approval_token: Optional[str] = Field(None, description="One-time confirmation authorization token.")
    start_date: Optional[str] = Field(None, description="Optional ISO start date filter (YYYY-MM-DD).")
    end_date: Optional[str] = Field(None, description="Optional ISO end date filter (YYYY-MM-DD).")
    language: Literal["en", "ar"] = Field("en", description="Report language ('en' or 'ar').")
    compare_period_a: Optional[PeriodWindow] = Field(None, description="Optional baseline period A for comparison.")
    compare_period_b: Optional[PeriodWindow] = Field(None, description="Optional comparison period B for comparison.")
    include_verified_appendix: bool = Field(True, description="Include deterministic dataset metadata and verified KPIs appendix.")


class GenerateReportOutput(BaseModel):
    status: str
    file_path: Optional[str] = None
    file_size_bytes: Optional[int] = None
    content_sha256: Optional[str] = None
    dataset_fingerprint: Optional[str] = None
    format: Optional[str] = None
    created_at: Optional[str] = None
    approval_status: str
    error_code: Optional[str] = None
    message: Optional[str] = None
    pending_action: Optional[Dict[str, Any]] = None


# ------------------------------------------------------------------------------
# 9. analyze_data (Dynamic, safe, session-bound analytical query tool)
# ------------------------------------------------------------------------------
class FilterCondition(BaseModel):
    column: str = Field(..., description="Dataset column name to filter on.")
    op: Literal["eq", "ne", "gt", "gte", "lt", "lte", "contains", "in"] = Field(
        "eq", description="Comparison operator."
    )
    value: Any = Field(..., description="Comparison value (or list of values for 'in').")


class AggregationSpec(BaseModel):
    column: str = Field(..., description="Column name (or 'line_revenue', 'line_profit', '*') to aggregate.")
    func: Literal["sum", "mean", "min", "max", "count", "distinct_count"] = Field(
        "sum", description="Aggregation function."
    )
    alias: Optional[str] = Field(None, description="Optional output field name.")


class AnalyzeDataInput(BaseModel):
    session_id: str = Field(..., description="Active session identifier.")
    filters: Optional[List[FilterCondition]] = Field(None, description="Optional list of AND filter conditions.")
    group_by: Optional[List[str]] = Field(None, description="Optional 1-3 non-sensitive columns to group by.")
    aggregations: List[AggregationSpec] = Field(
        ..., min_length=1, max_length=10, description="Deterministic aggregations to compute."
    )
    derived_metrics: Optional[List[Literal["gross_margin_percentage", "gross_profit", "net_revenue", "net_units", "unique_orders"]]] = Field(
        None,
        description="Optional approved deterministic group metrics computed from exact group sums (e.g. gross_margin_percentage = gross_profit / net_revenue * 100).",
    )
    start_date: Optional[str] = Field(None, description="Optional ISO start date filter (YYYY-MM-DD).")
    end_date: Optional[str] = Field(None, description="Optional ISO end date filter (YYYY-MM-DD).")
    compare_period_a: Optional[PeriodWindow] = Field(None, description="Optional baseline period A for comparison.")
    compare_period_b: Optional[PeriodWindow] = Field(None, description="Optional comparison period B for comparison.")
    sort_by: Optional[str] = Field(None, description="Optional result field/alias to sort by.")
    descending: bool = Field(True, description="Sort descending if True, ascending if False.")
    limit: int = Field(25, ge=1, le=100, description="Maximum result groups/rows to return (capped at 100).")


class AnalyzeDataOutput(BaseModel):
    status: str = "success"
    dataset_fingerprint: str = ""
    currency: str = "USD"
    row_count_matched: int = 0
    total_groups: int = 0
    truncated: bool = False
    group_by: List[str] = Field(default_factory=list)
    date_filter: Dict[str, Optional[str]] = Field(default_factory=dict)
    filters: List[Dict[str, Any]] = Field(default_factory=list)
    results: List[Dict[str, Any]] = Field(default_factory=list)
    returns_metrics: Optional[Dict[str, Any]] = None
    period_comparison: Optional[Dict[str, Any]] = None
    has_cost_data: bool = True
    profit_status: str = "AVAILABLE"
    notes: List[str] = Field(default_factory=list)
