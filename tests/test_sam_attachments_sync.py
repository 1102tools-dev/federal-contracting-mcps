"""The SAM attachments job (deploy/origin/sam-attachments/sync.py): when its status says ok."""
from __future__ import annotations

import datetime as dt
import importlib.util
import json
import sqlite3
import sys
import types
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _load(monkeypatch, tmp_path: Path):
    # The extraction libraries are not needed to judge a run; stub them so the test needs none.
    for name in ("pymupdf", "httpx", "docx", "openpyxl"):
        module = types.ModuleType(name)
        module.Document = module.Client = module.Headers = object
        monkeypatch.setitem(sys.modules, name, module)
    monkeypatch.setenv("SAM_ATTACHMENTS_DIR", str(tmp_path))
    spec = importlib.util.spec_from_file_location("sam_attachments_sync", ROOT / "deploy/origin/sam-attachments/sync.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


NOW = dt.datetime(2026, 12, 19, 4, 30, tzinfo=dt.timezone.utc)


def test_data_folder_comes_from_the_unit(monkeypatch, tmp_path: Path) -> None:
    sync = _load(monkeypatch, tmp_path)
    assert sync.DB_PATH == tmp_path / "state.sqlite" and sync.LOCK_PATH == tmp_path / "sync.lock"


def test_december_2026_silent_stop_is_not_ok(monkeypatch, tmp_path: Path) -> None:
    sync = _load(monkeypatch, tmp_path)
    # What the job saw: S3 refused HEAD, every changed notice's links were "transient", nothing uploaded.
    stats = Counter(notices_seen=7031, notices_changed=640, notices_unchanged=1206, s3_head_http_403=1500, err_ReadTimeout=2)
    problems = sync.health_problems(stats, "2026-12-16", NOW)
    assert problems == [
        "processed 640 changed notices but uploaded 0 (s3_head_http_403=1500, err_ReadTimeout=2)",
        "newest extracted posted_date 2026-12-16 is 2.2 days behind (limit 1)"]


def test_healthy_runs_and_quiet_days(monkeypatch, tmp_path: Path) -> None:
    sync = _load(monkeypatch, tmp_path)
    assert sync.health_problems(Counter(notices_changed=200, r2_uploaded=180), "2026-12-18", NOW) == []
    # Nothing changed since the last run is fine, while the newest extracted notice is recent.
    assert sync.health_problems(Counter(notices_unchanged=1800), "2026-12-18", NOW) == []
    # The posted date counts through the end of its day: the 17th is 1.2 days behind at 04:30 on the 19th.
    assert sync.health_problems(Counter(), "2026-12-17", NOW) == [
        "newest extracted posted_date 2026-12-17 is 1.2 days behind (limit 1)"]
    assert sync.health_problems(Counter(), None, NOW) == ["no extracted notice has a posted date"]
    # The circuit breaker and R2 failures say so, without a second "uploaded 0" line.
    assert sync.health_problems(Counter(notices_changed=3, r2_failed=2), "2026-12-18", NOW, tripped=True) == [
        "circuit_breaker_tripped", "r2_failed=2"]
    # --write-status-only and crashed runs have no run counters to judge.
    assert sync.health_problems(Counter(notices_changed=3), "2026-12-18", NOW, check_run=False) == []


def test_status_json_reports_ok_false_with_every_problem(monkeypatch, tmp_path: Path) -> None:
    sync = _load(monkeypatch, tmp_path)
    monkeypatch.setattr(sync, "BASE_DIR", tmp_path)
    monkeypatch.setattr(sync, "DB_PATH", tmp_path / "state.sqlite")
    uploads = []
    monkeypatch.setattr(sync, "upload_to_r2", lambda *a, **k: uploads.append(a[4]) or True)
    conn = sync.init_db()
    today = dt.datetime.now(dt.timezone.utc).date()
    conn.execute("INSERT INTO notices (notice_id, posted_date, files_extracted, gz_bytes) VALUES ('a', ?, 2, 1000)",
                 ((today - dt.timedelta(days=4)).isoformat(),))
    conn.commit()
    stats = Counter(notices_seen=10, notices_changed=4, s3_head_refused=7, s3_head_http_500=4)
    payload = sync.write_sync_status(None, "acct", "bucket", "tok", conn, days_window=7, stats=stats)
    assert payload["ok"] is False
    assert payload["last_run_changed"] == 4 and payload["last_run_s3_head_refused"] == 7
    assert payload["newest_posted_date"] == (today - dt.timedelta(days=4)).isoformat()
    assert payload["last_error"].startswith("processed 4 changed notices but uploaded 0 (s3_head_http_500=4)")
    assert "days behind" in payload["last_error"]
    assert json.loads((tmp_path / "status.json").read_text()) == payload
    assert uploads == ["_status.json"]
    conn.execute("UPDATE notices SET posted_date = ?", (today.isoformat(),))
    conn.commit()
    payload = sync.write_sync_status(None, "acct", "bucket", "tok", conn, days_window=7,
                                     stats=Counter(notices_changed=4, r2_uploaded=4))
    assert payload["ok"] is True and payload["last_error"] is None and payload["posted_lag_days"] < 0
    payload = sync.write_sync_status(None, "acct", "bucket", "tok", conn, days_window=7,
                                     last_error="KeyError: 'SAM_API_KEY'", check_run=False)
    assert payload["ok"] is False and payload["last_error"] == "KeyError: 'SAM_API_KEY'"
    sqlite3.connect(":memory:").close()


class _Page:
    def __init__(self, text: str) -> None:
        self._text = text

    def get_text(self, _kind: str) -> str:
        return self._text

    def get_images(self, full: bool = False) -> list:
        return []  # text drawn as vector paths or inside form objects: no page-level images

    def get_pixmap(self, dpi: int = 200):
        return types.SimpleNamespace(tobytes=lambda _fmt: b"png")


class _Doc(list):
    def close(self) -> None:
        pass


class _Queue:
    def __init__(self) -> None:
        self.items: list = []

    def put(self, item) -> None:
        self.items.append(item)


def _extract(sync, monkeypatch, pages: list[str], ocr_text: str, ocr_available: bool = True):
    monkeypatch.setattr(sync.pymupdf, "open", lambda **_kw: _Doc(_Page(t) for t in pages), raising=False)
    monkeypatch.setattr(sync, "OCR_AVAILABLE", ocr_available)
    monkeypatch.setattr(sync, "ocr_png_bytes", lambda _png, _timeout=20: ocr_text)
    q = _Queue()
    sync._extract_pdf(b"%PDF", q)
    kind, (text, n_pages, scanned, status) = q.items[-1]
    assert kind == "final"
    return text, n_pages, scanned, status


def test_image_less_pdf_with_no_text_layer_goes_to_ocr(monkeypatch, tmp_path: Path) -> None:
    # December 2026: wage determinations and conformed copies came back status "ok" with 0 chars,
    # because pages with no text layer were sent to OCR only when get_images() listed an image.
    sync = _load(monkeypatch, tmp_path)
    text, n_pages, scanned, status = _extract(sync, monkeypatch, ["", "", ""], "WAGE DETERMINATION NO. 2015-4547")
    assert n_pages == 3 and scanned == 3
    assert status == "ok_ocr"
    assert "WAGE DETERMINATION NO. 2015-4547" in text


def test_pdf_with_no_text_at_all_is_never_ok(monkeypatch, tmp_path: Path) -> None:
    sync = _load(monkeypatch, tmp_path)
    for ocr_available in (True, False):
        text, _pages, _scanned, status = _extract(sync, monkeypatch, ["", ""], "", ocr_available)
        assert text == "" and status == "needs_ocr"


def test_text_pdf_stays_ok_and_only_empty_pages_are_ocred(monkeypatch, tmp_path: Path) -> None:
    sync = _load(monkeypatch, tmp_path)
    body = "SECTION C - PERFORMANCE WORK STATEMENT. The contractor shall provide all labor and materials."
    text, n_pages, scanned, status = _extract(sync, monkeypatch, [body, ""], "")
    assert (n_pages, scanned, status) == (2, 1, "ok")
    assert body in text


def test_cached_empty_ok_pdfs_are_re_extracted(monkeypatch, tmp_path: Path) -> None:
    sync = _load(monkeypatch, tmp_path)
    assert sync.is_stale_empty_pdf_blob(".pdf", "ok", 0)
    assert sync.is_stale_empty_pdf_blob(".PDF", "ok", None)
    assert not sync.is_stale_empty_pdf_blob(".pdf", "ok", 3462)
    assert not sync.is_stale_empty_pdf_blob(".pdf", "needs_ocr", 0)  # already re-extracted: no loop
    assert not sync.is_stale_empty_pdf_blob(".docx", "ok", 0)
