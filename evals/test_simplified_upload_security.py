"""Permanent security & UX tests for Simplified Local CSV Upload & Reverse-Proxy Fail-Closed."""

from __future__ import annotations

from pathlib import Path

import pandas as pd
import pytest

from src.retailmind.data.loader import (
    DatasetManager,
    has_reverse_proxy_headers,
    is_trusted_local_runtime,
    verify_approved_synthetic_dataset,
)
from src.retailmind.tools.implementations import summarize_sales
from src.retailmind.tools.schemas import SummarizeSalesInput

WORKSPACE_ROOT = Path(__file__).resolve().parent.parent


def test_trusted_local_runtime_automatic_on_loopback_and_blocks_reverse_proxy(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ENVIRONMENT", raising=False)
    monkeypatch.delenv("RENDER", raising=False)
    monkeypatch.delenv("RAILWAY_ENVIRONMENT", raising=False)
    monkeypatch.delenv("RAILWAY_PROJECT_ID", raising=False)
    monkeypatch.setenv("RETAILMIND_SERVER_ADDRESS", "127.0.0.1")

    assert is_trusted_local_runtime(headers={"Host": "127.0.0.1:8501"}) is True
    assert has_reverse_proxy_headers({"Host": "localhost:8501"}) is False

    # Reverse proxy headers MUST fail closed even on 127.0.0.1
    for bad_hdrs in (
        {"Host": "127.0.0.1:8501", "X-Forwarded-For": "203.0.113.5"},
        {"Host": "127.0.0.1:8501", "Forwarded": "for=203.0.113.5"},
        {"Host": "127.0.0.1:8501", "CF-Connecting-IP": "198.51.100.2"},
        {"Host": "127.0.0.1:8501", "Via": "1.1 nginx"},
        {"Host": "127.0.0.1:8501", "X-Real-IP": "198.51.100.9"},
        {"Host": "demo.retailmind.example.com"},
    ):
        assert has_reverse_proxy_headers(bad_hdrs) is True
        assert is_trusted_local_runtime(headers=bad_hdrs) is False

    # Public hosting environment MUST fail closed
    monkeypatch.setenv("ENVIRONMENT", "production")
    assert is_trusted_local_runtime(headers={"Host": "127.0.0.1:8501"}) is False


def test_verify_dataset_allows_loopback_without_secret_and_blocks_proxy_or_public(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ENVIRONMENT", raising=False)
    monkeypatch.delenv("RENDER", raising=False)
    monkeypatch.delenv("RAILWAY_ENVIRONMENT", raising=False)
    monkeypatch.delenv("RETAILMIND_LOCAL_DEV_SECRET", raising=False)
    monkeypatch.setenv("RETAILMIND_SERVER_ADDRESS", "127.0.0.1")

    df = pd.DataFrame({"date": ["2026-01-05"], "product": ["Espresso"], "quantity": [2], "unit_price": [15.0]})

    # Direct loopback (no secret needed, no proxy headers) -> ALLOWED
    ok, _ = verify_approved_synthetic_dataset("store.csv", df, force_test_mode=None, request_headers={"Host": "127.0.0.1:8501"})
    assert ok is True

    # Reverse-proxied request -> BLOCKED unless force_test_mode=True
    monkeypatch.delenv("RETAILMIND_ENV", raising=False)
    # Note: in pytest, "pytest" in sys.modules triggers test allowance at line 209 only if we don't test is_trusted_local_runtime directly,
    # so we verify both is_trusted_local_runtime(proxy) == False AND explicit force_test_mode=False blocks it:
    ok_proxy, reason = verify_approved_synthetic_dataset("store.csv", df, force_test_mode=False, request_headers={"X-Forwarded-For": "8.8.8.8"})
    assert ok_proxy is False
    assert "UNAUTHENTICATED_DEMO_RESTRICTION" in reason


def test_large_multi_product_order_return_csv_upload(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify 1,200-row multi-product, multi-order, multi-return CSV registers and computes exact totals."""
    monkeypatch.setenv("RETAILMIND_DATA_DIR", str(tmp_path / "data"))
    rows = ["order_id,date,product,category,quantity,unit_price,unit_cost,region"]
    # 400 orders x 3 line items = 1,200 rows (every 10th order includes a return line)
    expected_rev = 0.0
    expected_gp = 0.0
    for i in range(400):
        oid = f"ORD-{i:04d}"
        d = f"2026-01-{(i % 28) + 1:02d}"
        # Line 1: Electronics, qty 2, price 50, cost 30 -> rev +100, gp +40
        rows.append(f"{oid},{d},USB Hub,Electronics,2,50.00,30.00,North")
        expected_rev += 100.0
        expected_gp += 40.0
        # Line 2: Accessories, qty 3, price 20, cost 10 -> rev +60, gp +30
        rows.append(f"{oid},{d},Desk Mat,Accessories,3,20.00,10.00,South")
        expected_rev += 60.0
        expected_gp += 30.0
        # Line 3: either sale (+40 rev, +16 gp) or return (-20 rev, -8 gp)
        if i % 10 == 0:
            rows.append(f"{oid},{d},Cable,Accessories,-2,10.00,6.00,East")
            expected_rev -= 20.0
            expected_gp -= 8.0
        else:
            rows.append(f"{oid},{d},Cable,Accessories,4,10.00,6.00,East")
            expected_rev += 40.0
            expected_gp += 16.0

    big_csv = tmp_path / "large_multi_store.csv"
    big_csv.write_text("\n".join(rows) + "\n", encoding="utf-8")

    ds = DatasetManager.register_dataset("s_big", big_csv, user_id="u_big", force_test_mode=True)
    assert len(ds.valid_df) == 1200

    res = summarize_sales(SummarizeSalesInput(session_id="s_big"))
    assert res["status"] == "success"
    assert res["total_orders"] == 400
    assert res["net_revenue"] == pytest.approx(expected_rev, abs=0.01)
    assert res["profit_metrics"]["gross_profit"] == pytest.approx(expected_gp, abs=0.01)
    assert res["returns_metrics"]["return_rows_count"] == 40


def test_end_user_upload_page_has_no_secret_drawer() -> None:
    app_src = (WORKSPACE_ROOT / "app.py").read_text(encoding="utf-8")
    assert "v3_dev_secret_input_field" not in app_src
    assert "btn_v3_auth_submit" not in app_src
