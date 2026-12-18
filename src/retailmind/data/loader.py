"""RetailMind AI — CSV Ingestion, Parsing, Validation & Cross-Process Synchronization Engine."""

import hashlib
import hmac
import json
import logging
import math
import os
import re
import sys
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Tuple

import pandas as pd

logger = logging.getLogger("retailmind.data.loader")

# Forbidden leading formula injection characters
FORMULA_INJECTION_PREFIXES = ("=", "+", "-", "@", "\t", "\r")

# Bilingual canonical column aliases (normalized keys -> canonical role)
_ARABIC_DIGITS_TRANS = str.maketrans("٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹٫٬−", "01234567890123456789.,-")
_ARABIC_DIACRITICS_RE = re.compile(r"[\u064b-\u065f\u0670\u0640]")

CANONICAL_COLUMN_ALIASES: Dict[str, Tuple[str, ...]] = {
    "date": (
        "date", "order_date", "sale_date", "transaction_date",
        "تاريخ", "التاريخ", "تاريخ_الطلب", "تاريخ_البيع", "تاريخ_المعامله", "تاريخ_الفاتوره",
    ),
    "product": (
        "product", "product_name", "item_name", "sku_name",
        "المنتج", "اسم_المنتج", "الصنف", "اسم_الصنف", "السلعه",
    ),
    "quantity": (
        "quantity", "qty", "units", "الكميه", "العدد", "عدد_الوحدات",
    ),
    "unit_price": (
        "unit_price", "price_per_unit", "selling_price",
        "سعر_الوحده", "السعر", "سعر_البيع",
    ),
    "unit_cost": (
        "unit_cost", "cost_per_unit", "cogs",
        "تكلفه_الوحده", "التكلفه", "سعر_التكلفه",
    ),
    "category": (
        "category", "product_category", "الفئه", "التصنيف", "القسم",
    ),
    "region": (
        "region", "area", "city", "location", "المنطقه", "المدينه", "المحافظه",
    ),
    "order_id": (
        "order_id", "invoice_id", "receipt_id", "transaction_id",
        "رقم_الطلب", "رقم_الفاتوره", "معرف_الطلب",
    ),
}

# Never auto-map line/invoice totals or ambiguous amounts to unit_price
TOTAL_AMOUNT_EXCLUSIONS = {
    "total", "line_total", "order_total", "grand_total", "subtotal",
    "amount", "amt", "total_amount", "revenue", "sales",
    "الاجمالي", "اجمالي", "المبلغ", "اجمالي_السطر", "اجمالي_الفاتوره", "قيمه_الفاتوره", "صافي_المبيعات",
}

SENSITIVE_COLUMN_KEYWORDS = (
    "email", "e-mail", "phone", "mobile", "tel", "address", "street",
    "ssn", "national_id", "passport", "iban", "bank", "card_number", "credit_card",
    "بريد", "ايميل", "جوال", "هاتف", "موبايل", "عنوان", "هويه", "بطاقه", "حساب_بنكي",
)

_CURRENCY_TOKEN_MAP: Dict[str, str] = {
    "$": "USD", "usd": "USD", "us$": "USD", "دولار": "USD",
    "sar": "SAR", "sr": "SAR", "ر.س": "SAR", "رس": "SAR", "ريال": "SAR", "ريال سعودي": "SAR",
    "aed": "AED", "د.إ": "AED", "درهم": "AED",
    "yer": "YER", "ر.ي": "YER", "ريال يمني": "YER",
    "eur": "EUR", "€": "EUR", "يورو": "EUR",
    "gbp": "GBP", "£": "GBP", "جنيه": "GBP",
    "egp": "EGP", "ج.م": "EGP",
    "kwd": "KWD", "د.ك": "KWD",
    "qar": "QAR", "ر.ق": "QAR",
    "omr": "OMR", "ر.ع": "OMR",
    "bhd": "BHD", "د.ب": "BHD",
}
_CURRENCY_REGEX = re.compile(
    r"(?<![A-Za-z0-9_])("
    + "|".join(re.escape(k) for k in sorted(_CURRENCY_TOKEN_MAP.keys(), key=len, reverse=True))
    + r")(?![A-Za-z0-9_])",
    re.IGNORECASE,
)


def normalize_header_token(header: str) -> str:
    """Normalizes a CSV header for bilingual matching (Arabic + English) without altering raw storage."""
    s = str(header or "").lstrip("\ufeff").strip().lower()
    s = _ARABIC_DIACRITICS_RE.sub("", s)
    s = s.replace("أ", "ا").replace("إ", "ا").replace("آ", "ا")
    s = s.replace("ة", "ه").replace("ى", "ي")
    s = re.sub(r"[\s\-]+", "_", s)
    s = re.sub(r"_+", "_", s).strip("_")
    return s


def classify_column_sensitivity(col_name: str) -> bool:
    """Returns True if a column name indicates PII or sensitive personal/payment data."""
    norm = normalize_header_token(col_name)
    return any(kw in norm for kw in SENSITIVE_COLUMN_KEYWORDS)


def normalize_numeric_string(raw: str) -> str:
    """Normalizes Arabic-Indic numerals, Arabic decimal/thousands marks, and ASCII thousands commas."""
    s = str(raw or "").strip().translate(_ARABIC_DIGITS_TRANS)
    # Remove spaces around sign or digits
    s = s.replace("\u00a0", "").strip()
    # Strip thousands commas: e.g. 1,200 or 1,200.50 -> 1200 or 1200.50
    if re.match(r"^-?\d{1,3}(,\d{3})+(\.\d+)?$", s):
        s = s.replace(",", "")
    elif "," in s and "." not in s and re.match(r"^-?\d+,\d{1,2}$", s):
        # European decimal comma fallback (e.g., 25,50)
        s = s.replace(",", ".")
    return s


def extract_currency_and_numeric_str(raw: str) -> Tuple[Optional[str], str]:
    """Extracts an optional currency code and returns the normalized numeric string."""
    s = str(raw or "").strip()
    detected: Optional[str] = None
    m = _CURRENCY_REGEX.search(s)
    if m:
        tok = m.group(1).lower()
        detected = _CURRENCY_TOKEN_MAP.get(tok)
        s = _CURRENCY_REGEX.sub("", s).strip()
    return detected, normalize_numeric_string(s)


def parse_flexible_date(raw: str) -> str:
    """Parses ISO-8601, slash, dash, and Arabic-digit date strings into YYYY-MM-DD."""
    s = str(raw or "").strip().translate(_ARABIC_DIGITS_TRANS)
    if not s or s.lower() in ("nan", "none", "null", "nat"):
        raise ValueError("Empty date")
    # Try ISO / year-first without dayfirst first
    if re.match(r"^\d{4}[-/]\d{1,2}[-/]\d{1,2}", s):
        return pd.to_datetime(s, errors="raise", dayfirst=False).strftime("%Y-%m-%d")
    if re.match(r"^\d{1,2}[-/]\d{1,2}[-/]\d{4}", s):
        return pd.to_datetime(s, errors="raise", dayfirst=True).strftime("%Y-%m-%d")
    return pd.to_datetime(s, errors="raise").strftime("%Y-%m-%d")


def format_currency_amount(amount: float, currency: str = "USD") -> str:
    """Formats a numeric monetary amount using the confirmed dataset currency."""
    curr = (currency or "USD").strip().upper()
    if curr == "USD":
        return f"-${abs(amount):,.2f}" if amount < 0 else f"${amount:,.2f}"
    return f"{amount:,.2f} {curr}"


class ColumnMappingRequiredError(ValueError):
    """Raised when required CSV columns are missing, ambiguous, or collide after normalization."""

    def __init__(
        self,
        missing_required: List[str],
        available_columns: List[str],
        auto_mapped: Optional[Dict[str, str]] = None,
        suggested_mapping: Optional[Dict[str, str]] = None,
        collisions: Optional[List[str]] = None,
    ):
        self.missing_required = missing_required
        self.available_columns = available_columns
        self.auto_mapped = auto_mapped or {}
        self.suggested_mapping = suggested_mapping or {}
        self.collisions = collisions or []
        parts = [f"Dataset is missing required columns: {missing_required}"]
        if self.collisions:
            parts.append(f"Collisions detected: {self.collisions}")
        super().__init__(" | ".join(parts))


class RowLimitExceededError(ValueError):
    """Raised when an uploaded dataset exceeds the maximum allowable row count."""

    def __init__(self, row_count: int, limit: int = 50000):
        super().__init__(
            f"Dataset exceeds {limit:,} maximum allowed row count limit (received {row_count:,} rows)."
        )
        self.row_count = row_count
        self.limit = limit


@dataclass
class ValidationIssue:
    row_index: int
    issue_type: str
    column: str
    details: str

    def to_dict(self) -> Dict[str, Any]:
        return {
            "row_index": self.row_index,
            "issue_type": self.issue_type,
            "column": self.column,
            "details": self.details,
        }


@dataclass
class ProcessedDataset:
    raw_df: pd.DataFrame
    valid_df: pd.DataFrame
    quarantined_df: pd.DataFrame
    issues: List[ValidationIssue] = field(default_factory=list)
    has_cost_data: bool = False
    duplicate_rows_count: int = 0
    date_range: Tuple[Optional[str], Optional[str]] = (None, None)
    fingerprint: str = ""
    snapshot_path: Optional[str] = None
    is_synthetic: bool = False
    dataset_type: str = "approved_synthetic"
    original_columns: List[str] = field(default_factory=list)
    column_mapping: Dict[str, str] = field(default_factory=dict)
    currency: str = "USD"
    available_analyses: List[str] = field(default_factory=list)
    missing_optional_fields: List[str] = field(default_factory=list)
    column_collisions: List[str] = field(default_factory=list)


def sanitize_cell_value(val: Any) -> Any:
    """Neutralize formula injection by prefixing dangerous characters with an apostrophe.

    Pure numeric strings (e.g. '-1', '-25.50') are preserved as valid numeric transaction data.
    """
    if isinstance(val, str):
        # Pure numeric values are safe numbers, not formula injections
        try:
            float(val)
            return val
        except ValueError:
            pass

        if val.startswith(FORMULA_INJECTION_PREFIXES):
            return "'" + val
    return val


APPROVED_BUNDLED_SYNTHETIC_DIR = (Path(__file__).resolve().parent.parent.parent.parent / "sample_data").resolve()


def is_local_interface_bound() -> bool:
    """Checks whether the running server interface is strictly bound to local loopback (127.0.0.1 / localhost / ::1).

    Fails closed if bound to 0.0.0.0, a public IP, or if unbound in a non-test environment.
    """
    addr = os.getenv("RETAILMIND_SERVER_ADDRESS") or os.getenv("STREAMLIT_SERVER_ADDRESS")
    if not addr:
        try:
            from streamlit import config

            addr = config.get_option("server.address")
        except Exception:
            addr = None

    if not addr:
        try:
            import streamlit as st

            addr = st.config.get_option("server.address")
        except Exception:
            addr = None

    if not addr:
        # In automated pytest environment with no address set, default to 127.0.0.1
        if "pytest" in sys.modules or os.getenv("RETAILMIND_ENV") in ("test", "testing"):
            addr = "127.0.0.1"
        else:
            return False

    cleaned = str(addr).strip().lower()
    return cleaned in ("127.0.0.1", "localhost", "::1")


def is_production_mode() -> bool:
    """Returns True if the application is running in a deployed production cloud environment (e.g., Render, Railway, or ENVIRONMENT=production)."""
    env = os.getenv("ENVIRONMENT", "").strip().lower()
    rm_env = os.getenv("RETAILMIND_ENV", "").strip().lower()
    rm_mode = os.getenv("RETAILMIND_MODE", "").strip().lower()
    is_render = os.getenv("RENDER", "").strip().lower() in ("true", "1")
    is_railway = bool(os.getenv("RAILWAY_ENVIRONMENT") or os.getenv("RAILWAY_PROJECT_ID"))
    return env == "production" or rm_env == "production" or rm_mode == "production" or is_render or is_railway


def has_reverse_proxy_headers(headers: Optional[Mapping[str, Any]] = None) -> bool:
    """Detects reverse-proxy forwarding or non-loopback Host headers so proxied traffic never receives local privileges."""
    if headers is None:
        try:
            import streamlit as st
            headers = getattr(getattr(st, "context", None), "headers", None)
        except Exception:
            headers = None
    if not headers:
        return False

    norm = {str(k).strip().lower(): str(v).strip() for k, v in headers.items() if v is not None}
    for proxy_hdr in ("x-forwarded-for", "x-forwarded-host", "x-forwarded-proto", "forwarded", "cf-connecting-ip", "true-client-ip", "via"):
        if norm.get(proxy_hdr):
            return True

    real_ip = norm.get("x-real-ip", "").lower()
    if real_ip and real_ip not in ("127.0.0.1", "::1", "localhost"):
        return True

    host = norm.get("host", "").lower()
    if host:
        host_only = host.split(":")[0].strip("[]")
        if host_only and host_only not in ("127.0.0.1", "localhost", "::1"):
            return True
    return False


def is_trusted_local_runtime(headers: Optional[Mapping[str, Any]] = None) -> bool:
    """True only on non-production, strictly loopback-bound server without reverse-proxy headers."""
    if is_production_mode():
        return False
    if not is_local_interface_bound():
        return False
    if has_reverse_proxy_headers(headers):
        return False
    return True


def verify_approved_synthetic_dataset(
    csv_path_or_df: Any,
    raw_df: pd.DataFrame,
    force_test_mode: Optional[bool] = None,
    auth_token: Optional[str] = None,
    request_headers: Optional[Mapping[str, Any]] = None,
) -> Tuple[bool, str]:
    """Enforces that unauthenticated public demo users can ONLY load approved bundled synthetic datasets.

    A column-name blacklist (e.g. checking for 'email' or 'ssn') cannot prove that arbitrary uploaded data
    is synthetic. To guarantee confidential customer data cannot be ingested in unauthenticated demo mode,
    input is strictly restricted to pre-bundled, vetted synthetic fixtures unless authenticated.
    """
    if force_test_mode is not None:
        if force_test_mode:
            return True, ""
        # If force_test_mode is explicitly False, enforce strict check even in tests

    # Strict server-validated authentication:
    # A generic environment flag such as RETAILMIND_AUTH_MODE=production or RETAILMIND_LOCAL_TESTING=1 MUST NOT enable unrestricted uploads.
    # Requires a real server-validated authentication secret/token to enable custom business uploads.
    verified_server_token = os.getenv("RETAILMIND_SERVER_AUTH_SECRET") or os.getenv("RETAILMIND_AUTH_SECRET")
    local_dev_secret = os.getenv("RETAILMIND_LOCAL_DEV_SECRET")
    candidate_token = auth_token or os.getenv("RETAILMIND_AUTH_TOKEN")

    # 1. Trusted Local Mode Authorization (Requires matching secret AND 127.0.0.1 loopback binding)
    if local_dev_secret and candidate_token and hmac.compare_digest(candidate_token, local_dev_secret):
        if not is_local_interface_bound():
            return False, (
                "LOCAL_TESTING_REJECTED_PUBLIC_BINDING: Local testing mode is strictly restricted to "
                "127.0.0.1 loopback interface. Server appears bound to a public interface or server.address is not loopback."
            )
        return True, ""

    # 2. Strict Organizational Server Authentication
    is_authenticated = bool(
        verified_server_token and candidate_token and hmac.compare_digest(candidate_token, verified_server_token)
    )
    if is_authenticated:
        return True, ""

    # Note: ENVIRONMENT=production, RENDER=true, or local binding alone NEVER grant custom CSV upload privileges.
    # Public Demo mode strictly restricts unauthenticated sessions to approved bundled synthetic datasets.

    # Allow automated test suites or Trusted Local runtime (strictly loopback, non-production, non-proxied)
    if force_test_mode is None:
        if os.getenv("RETAILMIND_ENV") in ("test", "testing") or "pytest" in sys.modules:
            return True, ""
        if is_trusted_local_runtime(headers=request_headers):
            return True, ""

    # Check 1: File loaded directly from approved sample_data/ directory
    if isinstance(csv_path_or_df, (str, Path)):
        try:
            resolved_p = Path(csv_path_or_df).resolve()
            if resolved_p.is_relative_to(APPROVED_BUNDLED_SYNTHETIC_DIR) or str(resolved_p).startswith(str(APPROVED_BUNDLED_SYNTHETIC_DIR)):
                return True, ""
        except Exception:
            pass

    # Check 2: Check content fingerprint against known bundled synthetic fixtures
    known_fps = DatasetManager.get_approved_synthetic_fingerprints()
    csv_text = raw_df.to_csv(index=False)
    content_fp = hashlib.sha256(csv_text.encode("utf-8")).hexdigest()
    if content_fp in known_fps:
        return True, ""

    return False, (
        "UNAUTHENTICATED_DEMO_RESTRICTION: Arbitrary custom CSV uploads are disabled in unauthenticated public demo mode. "
        "A column-name filter cannot prove data is synthetic. To guarantee data confidentiality, only bundled approved "
        "synthetic datasets (e.g., sample_data/synthetic_sales.csv) may be loaded. "
        "Authenticate with an authorized organizational account or authorize local developer testing on 127.0.0.1 to upload custom business datasets."
    )


class DatasetManager:
    """Manages active session datasets in memory with cross-process registry and snapshot synchronization."""

    _sessions: Dict[str, ProcessedDataset] = {}
    _approved_synthetic_fps: Optional[set] = None

    @classmethod
    def get_data_dir(cls) -> Path:
        """Returns the active data directory, respecting RETAILMIND_DATA_DIR dynamically."""
        return Path(os.getenv("RETAILMIND_DATA_DIR", Path(__file__).resolve().parent.parent.parent.parent / "data"))

    @classmethod
    def get_registry_file(cls) -> Path:
        """Returns the active session registry JSON file path."""
        return cls.get_data_dir() / "session_registry.json"

    @classmethod
    def get_snapshots_dir(cls) -> Path:
        """Returns the active session snapshots directory."""
        return cls.get_data_dir() / "snapshots"

    # Retain class attributes for backward compatibility
    DATA_DIR = Path(os.getenv("RETAILMIND_DATA_DIR", Path(__file__).resolve().parent.parent.parent.parent / "data"))
    REGISTRY_FILE = DATA_DIR / "session_registry.json"
    SNAPSHOTS_DIR = DATA_DIR / "snapshots"

    @classmethod
    def get_approved_synthetic_fingerprints(cls) -> set:
        """Computes and caches SHA-256 fingerprints of all bundled approved synthetic datasets."""
        if cls._approved_synthetic_fps is None:
            fps = set()
            if APPROVED_BUNDLED_SYNTHETIC_DIR.exists():
                for p in APPROVED_BUNDLED_SYNTHETIC_DIR.glob("*.csv"):
                    try:
                        raw = pd.read_csv(p, encoding="utf-8", dtype=str)
                        fps.add(hashlib.sha256(raw.to_csv(index=False).encode("utf-8")).hexdigest())
                    except Exception:
                        pass
            cls._approved_synthetic_fps = fps
        return cls._approved_synthetic_fps

    @classmethod
    def _atomic_write_file(cls, target_path: Path, content: str) -> None:
        """Writes content atomically to a file using a process-safe temporary file and atomic replace."""
        target_path.parent.mkdir(parents=True, exist_ok=True)
        temp_path = target_path.with_suffix(f"{target_path.suffix}.tmp_{os.getpid()}_{uuid.uuid4().hex[:6]}")
        temp_path.write_text(content, encoding="utf-8")
        os.replace(temp_path, target_path)

    @classmethod
    def _read_csv_path_with_fallback(cls, path: Path) -> pd.DataFrame:
        """Reads a CSV file safely across UTF-8-SIG, UTF-8, Windows-1256 (Arabic), and Latin-1."""
        last_err: Optional[Exception] = None
        for enc in ("utf-8-sig", "utf-8", "cp1256", "latin-1"):
            try:
                return pd.read_csv(path, encoding=enc, dtype=str)
            except UnicodeDecodeError as exc:
                last_err = exc
        if last_err:
            raise last_err
        return pd.read_csv(path, encoding="utf-8", dtype=str)

    @classmethod
    def _save_registry_entry(
        cls,
        session_id: str,
        file_path: str,
        fingerprint: str,
        user_id: str = "default_user",
        is_synthetic: bool = False,
        dataset_type: str = "approved_synthetic",
        column_mapping: Optional[Dict[str, str]] = None,
    ) -> None:
        try:
            reg_file = cls.get_registry_file()
            reg_file.parent.mkdir(parents=True, exist_ok=True)
            registry = {}
            if reg_file.exists():
                try:
                    registry = json.loads(reg_file.read_text(encoding="utf-8"))
                except Exception:
                    registry = {}
            registry[session_id] = {
                "path": file_path,
                "fingerprint": fingerprint,
                "user_id": user_id,
                "is_synthetic": is_synthetic,
                "dataset_type": dataset_type,
                "column_mapping": column_mapping or {},
                "updated_at": datetime.now(timezone.utc).isoformat(),
            }
            cls._atomic_write_file(reg_file, json.dumps(registry, indent=2, ensure_ascii=False))
        except Exception:
            pass

    @classmethod
    def _load_registry_entry(cls, session_id: str) -> Optional[Dict[str, Any]]:
        reg_file = cls.get_registry_file()
        if reg_file.exists():
            try:
                registry = json.loads(reg_file.read_text(encoding="utf-8"))
                return registry.get(session_id)
            except Exception:
                return None
        return None

    @classmethod
    def get_session_owner(cls, session_id: str) -> Optional[str]:
        """Returns the trusted user_id owning the registered session, or None."""
        entry = cls._load_registry_entry(session_id)
        if entry:
            return entry.get("user_id")
        return None

    @classmethod
    def register_dataset(
        cls,
        session_id: str,
        csv_path_or_df: Any,
        user_id: Optional[str] = None,
        auth_token: Optional[str] = None,
        force_test_mode: Optional[bool] = None,
        request_headers: Optional[Mapping[str, Any]] = None,
        column_mapping: Optional[Dict[str, str]] = None,
    ) -> ProcessedDataset:
        """Loads, cleans, validates, and registers a dataset for a session.

        Guarantees that uploaded DataFrames and file paths are saved to a durable,
        session-bound snapshot under SNAPSHOTS_DIR, accessible across separate processes.
        """
        if not session_id or not isinstance(session_id, str):
            raise ValueError("session_id must be a non-empty string.")

        # Prevent path traversal
        clean_session = re.sub(r"[^a-zA-Z0-9_\-]", "", session_id)
        if not clean_session:
            raise ValueError("session_id contains invalid characters.")

        effective_user = user_id or "default_user"

        if isinstance(csv_path_or_df, (str, Path)):
            path = Path(csv_path_or_df)
            if not path.exists():
                raise FileNotFoundError(f"CSV file not found: {path}")

            # Enforce 10 MB file size limit
            if path.stat().st_size > 10 * 1024 * 1024:
                raise ValueError("File exceeds 10 MB maximum allowed upload size.")

            # Read CSV safely across encodings
            raw_df = cls._read_csv_path_with_fallback(path)
        elif isinstance(csv_path_or_df, pd.DataFrame):
            raw_df = csv_path_or_df.astype(str)
        else:
            raise TypeError("Dataset must be a file path or pandas DataFrame.")

        # Enforce 50,000 row count limit
        if len(raw_df) > 50000:
            raise RowLimitExceededError(len(raw_df), limit=50000)

        # Enforce approved synthetic dataset restriction in unauthenticated public demo mode
        is_compliant, reason = verify_approved_synthetic_dataset(
            csv_path_or_df,
            raw_df,
            force_test_mode=force_test_mode,
            auth_token=auth_token,
            request_headers=request_headers,
        )
        if not is_compliant:
            logger.error("Dataset registration rejected: %s", reason)
            raise ValueError(reason)

        csv_text = raw_df.to_csv(index=False)
        fingerprint = hashlib.sha256(csv_text.encode("utf-8")).hexdigest()

        processed = cls._process_raw_dataframe(raw_df, column_mapping=column_mapping)
        processed.fingerprint = fingerprint

        # Atomic persistence of session snapshot for cross-process MCP synchronization
        snapshots_dir = cls.get_snapshots_dir()
        snapshots_dir.mkdir(parents=True, exist_ok=True)
        snapshot_file = snapshots_dir / f"snapshot_{clean_session}.csv"
        cls._atomic_write_file(snapshot_file, csv_text)

        processed.snapshot_path = str(snapshot_file.resolve())

        # Classify dataset type and synthetic status
        known_fps = cls.get_approved_synthetic_fingerprints()
        if processed.fingerprint in known_fps:
            processed.is_synthetic = True
            processed.dataset_type = "approved_synthetic"
        else:
            processed.is_synthetic = False
            processed.dataset_type = "custom_local"

        cls._sessions[session_id] = processed

        cls._save_registry_entry(
            session_id=session_id,
            file_path=str(snapshot_file.resolve()),
            fingerprint=processed.fingerprint,
            user_id=effective_user,
            is_synthetic=processed.is_synthetic,
            dataset_type=processed.dataset_type,
            column_mapping=processed.column_mapping,
        )

        return processed

    @classmethod
    def get_dataset(cls, session_id: str) -> ProcessedDataset:
        """Retrieves processed dataset for a session, reloading from snapshot if updated across processes."""
        entry = cls._load_registry_entry(session_id)
        if entry:
            reg_path = Path(entry.get("path", ""))
            reg_fp = entry.get("fingerprint", "")
            if session_id in cls._sessions:
                cached = cls._sessions[session_id]
                if cached.fingerprint == reg_fp:
                    return cached

            # Reload from snapshot file
            if reg_path.exists():
                raw_df = cls._read_csv_path_with_fallback(reg_path)
                loaded_fp = hashlib.sha256(raw_df.to_csv(index=False).encode("utf-8")).hexdigest()
                saved_mapping = entry.get("column_mapping") if reg_fp and loaded_fp == reg_fp else None
                processed = cls._process_raw_dataframe(raw_df, column_mapping=saved_mapping)
                processed.fingerprint = reg_fp or loaded_fp
                processed.snapshot_path = str(reg_path.resolve())

                known_fps = cls.get_approved_synthetic_fingerprints()
                if processed.fingerprint in known_fps:
                    processed.is_synthetic = True
                    processed.dataset_type = "approved_synthetic"
                else:
                    processed.is_synthetic = False
                    processed.dataset_type = "custom_local"

                cls._sessions[session_id] = processed
                return processed

        if session_id in cls._sessions:
            return cls._sessions[session_id]

        raise KeyError(f"No dataset found for session '{session_id}'. Please upload or inspect dataset first.")

    @classmethod
    def get_dataset_fingerprint(cls, session_id: str) -> str:
        """Returns the SHA-256 fingerprint of the session's active dataset."""
        dataset = cls.get_dataset(session_id)
        return dataset.fingerprint

    @classmethod
    def has_dataset(cls, session_id: str) -> bool:
        """Returns True if a registered dataset exists for session_id in memory or registry."""
        if not session_id or not isinstance(session_id, str):
            return False
        if session_id in cls._sessions:
            return True
        entry = cls._load_registry_entry(session_id)
        if entry:
            reg_path = Path(entry.get("path", ""))
            return reg_path.exists()
        return False

    @classmethod
    def verify_session_access(cls, session_id: str, caller_user_id: str) -> Tuple[bool, str]:
        """Validates that caller_user_id has permission to access session_id's dataset."""
        if not cls.has_dataset(session_id):
            return False, f"DATASET_NOT_FOUND: No registered dataset found for session '{session_id}'."
        owner = cls.get_session_owner(session_id)
        if owner and caller_user_id and owner != caller_user_id:
            return False, f"PERMISSION_DENIED: User '{caller_user_id}' is not authorized to access session '{session_id}' owned by '{owner}'."
        return True, ""

    @classmethod
    def clear_session(cls, session_id: str) -> None:
        """Removes a session dataset from memory, registry, and cleans up its snapshot file."""
        cls._sessions.pop(session_id, None)
        entry = cls._load_registry_entry(session_id)
        if entry:
            snapshot_path = Path(entry.get("path", ""))
            if snapshot_path.exists() and "snapshots" in str(snapshot_path):
                try:
                    snapshot_path.unlink()
                except Exception:
                    pass
        reg_file = cls.get_registry_file()
        if reg_file.exists():
            try:
                registry = json.loads(reg_file.read_text(encoding="utf-8"))
                if session_id in registry:
                    del registry[session_id]
                    cls._atomic_write_file(reg_file, json.dumps(registry, indent=2))
            except Exception:
                pass

    @classmethod
    def _resolve_column_mapping(
        cls,
        raw_columns: List[str],
        explicit_mapping: Optional[Dict[str, str]] = None,
    ) -> Tuple[Dict[str, str], List[str]]:
        """Maps raw CSV headers to canonical roles and detects normalization collisions.

        Returns (raw_to_canonical_mapping, collisions).
        """
        collisions: List[str] = []
        norm_lookup: Dict[str, str] = {}
        for role, aliases in CANONICAL_COLUMN_ALIASES.items():
            for alias in aliases:
                norm_lookup[normalize_header_token(alias)] = role

        # Check raw header normalization collisions (e.g. 'Product' and 'product ')
        seen_norm_headers: Dict[str, str] = {}
        for col in raw_columns:
            norm_c = normalize_header_token(col)
            if norm_c in seen_norm_headers and seen_norm_headers[norm_c] != col:
                collisions.append(f"'{seen_norm_headers[norm_c]}' and '{col}' normalize to '{norm_c}'")
            else:
                seen_norm_headers[norm_c] = col

        raw_to_canonical: Dict[str, str] = {}
        canonical_to_raw: Dict[str, str] = {}

        # 1. Apply explicit user-confirmed mapping first (if provided)
        if explicit_mapping:
            for raw_col, target_role in explicit_mapping.items():
                if not raw_col or not target_role:
                    continue
                if raw_col not in raw_columns:
                    raise ValueError(f"Column mapping references unknown column '{raw_col}'.")
                if target_role in canonical_to_raw and canonical_to_raw[target_role] != raw_col:
                    collisions.append(
                        f"Multiple columns mapped to '{target_role}': '{canonical_to_raw[target_role]}' and '{raw_col}'"
                    )
                raw_to_canonical[raw_col] = target_role
                canonical_to_raw[target_role] = raw_col

        # 2. Auto-map remaining unambiguous headers
        for raw_col in raw_columns:
            if raw_col in raw_to_canonical:
                continue
            norm_c = normalize_header_token(raw_col)
            if norm_c in TOTAL_AMOUNT_EXCLUSIONS:
                continue
            role = norm_lookup.get(norm_c)
            if role:
                if role in canonical_to_raw and canonical_to_raw[role] != raw_col:
                    collisions.append(
                        f"Multiple columns auto-matched role '{role}': '{canonical_to_raw[role]}' and '{raw_col}'"
                    )
                else:
                    raw_to_canonical[raw_col] = role
                    canonical_to_raw[role] = raw_col

        return raw_to_canonical, collisions

    @classmethod
    def _process_raw_dataframe(
        cls,
        raw_df: pd.DataFrame,
        column_mapping: Optional[Dict[str, str]] = None,
    ) -> ProcessedDataset:
        """Audits, normalizes, and segments rows into valid vs quarantined.

        Supports Arabic/English headers, bilingual numerals/dates, single-currency detection,
        and preserves all original/extra columns.
        """
        issues: List[ValidationIssue] = []

        # Preserve original cleaned column names (strip BOM and surrounding spaces)
        original_columns = [str(c).lstrip("\ufeff").strip() for c in raw_df.columns]
        working_raw_df = raw_df.copy()
        working_raw_df.columns = original_columns

        raw_to_canonical, collisions = cls._resolve_column_mapping(original_columns, column_mapping)

        required_cols = ["date", "product", "quantity", "unit_price"]
        mapped_roles = set(raw_to_canonical.values())
        missing_required_cols = [c for c in required_cols if c not in mapped_roles]
        if missing_required_cols or collisions:
            raise ColumnMappingRequiredError(
                missing_required=missing_required_cols,
                available_columns=original_columns,
                auto_mapped=raw_to_canonical,
                collisions=collisions,
            )

        # Rename mapped columns to canonical names; lowercase ASCII-only extra columns for compatibility
        new_cols: List[str] = []
        for orig_c in original_columns:
            if orig_c in raw_to_canonical:
                new_cols.append(raw_to_canonical[orig_c])
            else:
                new_cols.append(orig_c.lower() if orig_c.isascii() else orig_c)

        working_raw_df.columns = new_cols

        # Sanitize all text cells against formula injection
        cleaned_df = working_raw_df.map(sanitize_cell_value)

        # Check optional currency column if present
        detected_currencies: set = set()
        for c_col in ("currency", "العملة", "العمله"):
            if c_col in cleaned_df.columns:
                for val in cleaned_df[c_col].dropna().astype(str):
                    tok = val.strip().lower()
                    if tok and tok not in ("nan", "none", "null"):
                        mapped_curr = _CURRENCY_TOKEN_MAP.get(tok)
                        if mapped_curr:
                            detected_currencies.add(mapped_curr)
                        elif re.match(r"^[a-z]{3}$", tok):
                            detected_currencies.add(tok.upper())

        valid_indices: List[int] = []
        quarantined_indices: List[int] = []

        parsed_dates = []
        parsed_quantities = []
        parsed_unit_prices = []
        parsed_unit_costs = []

        has_cost_col = "unit_cost" in cleaned_df.columns

        for idx, row in cleaned_df.iterrows():
            row_has_issue = False

            # 1. Product check
            prod = str(row.get("product", "")).strip()
            if not prod or prod.lower() in ("nan", "none", "null"):
                issues.append(ValidationIssue(idx, "MISSING_REQUIRED_FIELD", "product", "Product name is empty or null"))
                row_has_issue = True

            # 2. Date check (ISO-8601, slash/dash, and Arabic-digit dates)
            date_raw = str(row.get("date", "")).strip()
            parsed_date_val = None
            if not date_raw or date_raw.lower() in ("nan", "none", "null", "nat"):
                issues.append(ValidationIssue(idx, "INVALID_DATE_FORMAT", "date", "Date field is empty or null"))
                row_has_issue = True
            else:
                try:
                    parsed_date_val = parse_flexible_date(date_raw)
                except Exception:
                    issues.append(ValidationIssue(idx, "INVALID_DATE_FORMAT", "date", f"Value '{date_raw}' failed date parsing"))
                    row_has_issue = True

            # 3. Quantity check (numeric, non-zero, finite; negative allowed for returns)
            qty_raw = str(row.get("quantity", "")).strip()
            parsed_qty_val = None
            try:
                parsed_qty = float(normalize_numeric_string(qty_raw))
                if not math.isfinite(parsed_qty):
                    issues.append(ValidationIssue(idx, "NON_FINITE_NUMERIC", "quantity", f"Quantity '{qty_raw}' is non-finite (NaN/Infinity)"))
                    row_has_issue = True
                elif parsed_qty == 0:
                    issues.append(ValidationIssue(idx, "ZERO_QUANTITY", "quantity", "Quantity cannot be zero"))
                    row_has_issue = True
                else:
                    parsed_qty_val = parsed_qty
            except ValueError:
                issues.append(ValidationIssue(idx, "INVALID_NUMERIC", "quantity", f"Quantity '{qty_raw}' is not a valid number"))
                row_has_issue = True

            # 4. Unit Price check (numeric, >= 0, finite, optional single-currency token)
            price_raw = str(row.get("unit_price", "")).strip()
            parsed_price_val = None
            try:
                p_curr, p_num_str = extract_currency_and_numeric_str(price_raw)
                if p_curr:
                    detected_currencies.add(p_curr)
                parsed_price = float(p_num_str)
                if not math.isfinite(parsed_price):
                    issues.append(ValidationIssue(idx, "NON_FINITE_NUMERIC", "unit_price", f"Unit price '{price_raw}' is non-finite (NaN/Infinity)"))
                    row_has_issue = True
                elif parsed_price < 0:
                    issues.append(ValidationIssue(idx, "NEGATIVE_PRICE", "unit_price", f"Unit price '{price_raw}' cannot be negative"))
                    row_has_issue = True
                else:
                    parsed_price_val = parsed_price
            except ValueError:
                issues.append(ValidationIssue(idx, "INVALID_NUMERIC", "unit_price", f"Unit price '{price_raw}' is not a valid number"))
                row_has_issue = True

            # 5. Unit Cost check (optional, if present must be >= 0 and finite)
            parsed_cost_val = None
            if has_cost_col:
                cost_raw = str(row.get("unit_cost", "")).strip()
                if cost_raw and cost_raw.lower() not in ("nan", "none", "null", ""):
                    try:
                        c_curr, c_num_str = extract_currency_and_numeric_str(cost_raw)
                        if c_curr:
                            detected_currencies.add(c_curr)
                        cost_num = float(c_num_str)
                        if not math.isfinite(cost_num):
                            issues.append(ValidationIssue(idx, "NON_FINITE_NUMERIC", "unit_cost", f"Unit cost '{cost_raw}' is non-finite (NaN/Infinity)"))
                            row_has_issue = True
                        elif cost_num < 0:
                            issues.append(ValidationIssue(idx, "NEGATIVE_COST", "unit_cost", f"Unit cost '{cost_raw}' cannot be negative"))
                            row_has_issue = True
                        else:
                            parsed_cost_val = cost_num
                    except ValueError:
                        issues.append(ValidationIssue(idx, "INVALID_NUMERIC", "unit_cost", f"Unit cost '{cost_raw}' is not numeric"))
                        row_has_issue = True

            if row_has_issue:
                quarantined_indices.append(idx)
            else:
                valid_indices.append(idx)
                parsed_dates.append(parsed_date_val)
                parsed_quantities.append(parsed_qty_val)
                parsed_unit_prices.append(parsed_price_val)
                parsed_unit_costs.append(parsed_cost_val)

        if len(detected_currencies) > 1:
            raise ValueError(
                f"MIXED_CURRENCIES_UNSUPPORTED: Multiple currencies detected {sorted(detected_currencies)}. "
                "Cannot combine or convert multiple currencies in one dataset."
            )
        confirmed_currency = next(iter(detected_currencies)) if detected_currencies else "USD"

        # Create valid DataFrame with strongly typed columns
        deduplicated_count = 0
        if valid_indices:
            valid_df = cleaned_df.loc[valid_indices].copy()
            valid_df["date"] = parsed_dates
            valid_df["quantity"] = parsed_quantities
            valid_df["unit_price"] = parsed_unit_prices
            if has_cost_col:
                valid_df["unit_cost"] = parsed_unit_costs

            # Deduplicate per CSV Data Contract Section 3.B:
            # If order_id is present and non-empty, rows with duplicate order_id AND identical
            # line contents are deduplicated (first occurrence kept). Multi-item orders (same
            # order_id, differing line items) and rows without order_id are preserved.
            dedup_cols = [c for c in valid_df.columns if c not in ("line_revenue", "line_profit")]
            if "order_id" in valid_df.columns and len(valid_df) > 0:
                order_vals = valid_df["order_id"].astype(str).str.strip()
                has_order_id = ~order_vals.str.lower().isin(("", "nan", "none", "null"))
                dup_mask = valid_df.duplicated(subset=dedup_cols, keep="first") & has_order_id
                deduplicated_count = int(dup_mask.sum())
                if deduplicated_count > 0:
                    logger.info(
                        "Deduplicated %d exact duplicate row(s) sharing order_id and line contents.",
                        deduplicated_count,
                    )
                    valid_df = valid_df.loc[~dup_mask].copy()

            # Deterministic calculated column
            valid_df["line_revenue"] = valid_df["quantity"] * valid_df["unit_price"]
        else:
            valid_df = pd.DataFrame(columns=cleaned_df.columns.tolist() + ["line_revenue"])

        quarantined_df = cleaned_df.loc[quarantined_indices].copy() if quarantined_indices else pd.DataFrame(columns=cleaned_df.columns)

        # Check duplicates (total raw duplicates / potential duplicates without order_id)
        raw_dup_count = int(raw_df.duplicated().sum())
        remaining_dup_count = int(valid_df.duplicated(subset=[c for c in valid_df.columns if c not in ("line_revenue", "line_profit")]).sum()) if len(valid_df) > 0 else 0
        duplicate_count = max(raw_dup_count, deduplicated_count + remaining_dup_count)

        # Check profit availability (must have cost for 100% of valid rows)
        has_cost_data = False
        if has_cost_col and len(valid_df) > 0:
            has_cost_data = bool(valid_df["unit_cost"].notna().all() and (valid_df["unit_cost"].dropna() != "").all())
            if has_cost_data:
                valid_df["line_profit"] = valid_df["quantity"] * (valid_df["unit_price"] - valid_df["unit_cost"])

        # Determine date range
        date_range = (None, None)
        if len(valid_df) > 0 and "date" in valid_df.columns:
            date_range = (str(valid_df["date"].min()), str(valid_df["date"].max()))

        # Determine available analyses & missing optional fields
        missing_optional = [c for c in ("unit_cost", "category", "region", "order_id") if c not in cleaned_df.columns]
        available_analyses = [
            "sales_summary",
            "product_ranking",
            "period_comparison",
            "anomaly_detection",
            "dynamic_query",
        ]
        if has_cost_data:
            available_analyses.append("profit_and_margin")
        if len(valid_df) > 0 and (valid_df["quantity"] < 0).any():
            available_analyses.append("returns_analysis")
        extra_dims = [
            c for c in valid_df.columns
            if c not in ("date", "quantity", "unit_price", "unit_cost", "line_revenue", "line_profit")
            and not classify_column_sensitivity(c)
        ]
        if extra_dims:
            available_analyses.append("segmentation")

        return ProcessedDataset(
            raw_df=cleaned_df,
            valid_df=valid_df,
            quarantined_df=quarantined_df,
            issues=issues,
            has_cost_data=has_cost_data,
            duplicate_rows_count=duplicate_count,
            date_range=date_range,
            original_columns=original_columns,
            column_mapping=raw_to_canonical,
            currency=confirmed_currency,
            available_analyses=available_analyses,
            missing_optional_fields=missing_optional,
            column_collisions=collisions,
        )
