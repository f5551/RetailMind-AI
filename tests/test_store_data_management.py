"""Unit tests for Store Data Management V1 helpers (zero Gemini API calls)."""

from pathlib import Path
import pandas as pd

from src.retailmind.data.loader import DatasetManager
from src.retailmind.memory.manager import SQLiteMemoryManager
from src.retailmind.ui.i18n import t


def test_remove_active_dataset_cleans_snapshot_and_preserves_reports_and_memory(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("RETAILMIND_DATA_DIR", str(tmp_path / "rm_data"))
    monkeypatch.setenv("RETAILMIND_LOCAL_DEV_SECRET", "test-secret")
    DatasetManager._sessions.clear()

    from app import remove_active_dataset

    sample_src = Path(__file__).resolve().parent.parent / "sample_data" / "synthetic_sales.csv"
    sess_id = "sess_rm_v1"
    user_id = "user_rm_v1"
    processed = DatasetManager.register_dataset(sess_id, sample_src, user_id=user_id)
    snapshot_p = Path(processed.snapshot_path)
    assert snapshot_p.exists()

    mem = SQLiteMemoryManager()
    mem.record_task_memory(
        user_id=user_id,
        session_id=sess_id,
        task_id="t_rm_01",
        query="Total?",
        dataset_fingerprint=processed.fingerprint,
        summary="Revenue=$2945",
        task_status="SUCCESS",
        is_verified=True,
    )
    mem.close()

    saved_report = [{"title": "Exec Report", "file_path": "reports/r1.md"}]
    state = {
        "session_id": sess_id,
        "user_id": user_id,
        "dataset_loaded": True,
        "active_csv_path": str(snapshot_p),
        "active_filename": "synthetic_sales.csv",
        "dataset_fingerprint": processed.fingerprint,
        "chat_history": [{"role": "user", "content": "hi"}],
        "pending_approval": {"title": "Report"},
        "last_generated_report": "reports/r1.md",
        "staged_prompt": "some query",
        "session_reports": saved_report,
        "uploader_key_nonce": 0,
    }

    remove_active_dataset(state)

    assert state["dataset_loaded"] is False
    assert state["active_csv_path"] is None
    assert state["dataset_fingerprint"] == ""
    assert state["chat_history"] == []
    assert state["pending_approval"] is None
    assert state["staged_prompt"] is None
    assert state["uploader_key_nonce"] == 1
    assert state["session_reports"] == saved_report
    assert not snapshot_p.exists()
    assert not DatasetManager.has_dataset(sess_id)
    assert sample_src.exists()

    mem2 = SQLiteMemoryManager()
    assert len(mem2.retrieve_relevant_context(user_id=user_id, dataset_fingerprint=processed.fingerprint)) == 1
    mem2.close()


def test_export_safe_csv_bytes_supports_arabic_and_neutralizes_formulas():
    from app import export_safe_csv_bytes

    df = pd.DataFrame({
        "product": ["سماعة لاسلكية", "=CMD|'/C calc'!A0", "+1+1", "@SUM(A1)", "-evil"],
        "quantity": [2, -1, 3, 4, 5],
        "unit_price": [150.0, 50.0, 20.0, 10.0, 5.0],
    })
    raw_bytes = export_safe_csv_bytes(df)
    assert raw_bytes.startswith(b"\xef\xbb\xbf")  # UTF-8-SIG BOM for Arabic Excel
    decoded = raw_bytes.decode("utf-8-sig")
    assert "سماعة لاسلكية" in decoded
    assert "'=CMD" in decoded
    assert "'+1+1" in decoded
    assert "'@SUM" in decoded
    assert "'-evil" in decoded
    assert ",-1," in decoded  # Plain negative quantity preserved


def test_build_quarantined_preview_df_attaches_rejection_reasons(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("RETAILMIND_DATA_DIR", str(tmp_path / "rm_data"))
    monkeypatch.setenv("RETAILMIND_LOCAL_DEV_SECRET", "test-secret")
    DatasetManager._sessions.clear()

    from app import build_quarantined_preview_df

    csv_p = tmp_path / "mixed.csv"
    csv_p.write_text(
        "date,product,quantity,unit_price\n"
        "2026-01-05,منتج صالح,3,100\n"
        "not-a-date,منتج مرفوض,2,50\n",
        encoding="utf-8",
    )
    ds = DatasetManager.register_dataset("sess_q_v1", csv_p, user_id="u_q")
    assert len(ds.valid_df) == 1
    assert len(ds.quarantined_df) == 1

    q_ar = build_quarantined_preview_df(ds, "ar")
    q_en = build_quarantined_preview_df(ds, "en")
    assert "سبب_الرفض" in q_ar.columns
    assert "rejection_reason" in q_en.columns
    assert len(str(q_ar["سبب_الرفض"].iloc[0])) > 0


def test_store_data_v1_i18n_keys_present():
    keys = [
        "data_temp_storage_notice",
        "data_replace_confirm_btn",
        "data_replace_cancel_btn",
        "data_remove_btn",
        "data_remove_confirm_yes",
        "data_btn_download_clean",
        "data_btn_download_rejected",
        "data_quality_title",
    ]
    for k in keys:
        assert t(k, "ar") != k
        assert t(k, "en") != k
