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
        "newest extracted posted_date 2026-12-16 is 2.0 days behind (limit 1)"]


def test_healthy_runs_and_quiet_days(monkeypatch, tmp_path: Path) -> None:
    sync = _load(monkeypatch, tmp_path)
    assert sync.health_problems(Counter(notices_changed=200, r2_uploaded=180), "2026-12-18", NOW) == []
    # Nothing changed since the last run is fine, while the newest extracted notice is recent.
    assert sync.health_problems(Counter(notices_unchanged=1800), "2026-12-18", NOW) == []
    # The posted date counts through the end of its day, and NOW is a Saturday: only Friday the 18th counts.
    assert sync.health_problems(Counter(), "2026-12-17", NOW) == []
    assert sync.health_problems(Counter(), "2026-12-17", NOW + dt.timedelta(days=2)) == [
        "newest extracted posted_date 2026-12-17 is 1.2 days behind (limit 1)"]
    assert sync.health_problems(Counter(), None, NOW) == ["no extracted notice has a posted date"]
    # The circuit breaker and R2 failures say so, without a second "uploaded 0" line.
    assert sync.health_problems(Counter(notices_changed=3, r2_failed=2), "2026-12-18", NOW, tripped=True) == [
        "circuit_breaker_tripped", "r2_failed=2"]
    # --write-status-only and crashed runs have no run counters to judge.
    assert sync.health_problems(Counter(notices_changed=3), "2026-12-18", NOW, check_run=False) == []


def test_weekends_and_federal_holidays_do_not_count_toward_the_lag(monkeypatch, tmp_path: Path) -> None:
    sync = _load(monkeypatch, tmp_path)
    at = lambda *a: dt.datetime(*a, tzinfo=dt.timezone.utc)
    # 2026-12-26: nothing with attachments was posted on Christmas Day, and the job was marked failed.
    assert sync.health_problems(Counter(), "2026-12-24", at(2026, 12, 26, 4, 1)) == []
    assert sync.posted_lag_days("2026-12-24", at(2026, 12, 26, 4, 1)) == 0
    # Friday the 25th to Monday the 28th is one quiet stretch; a job that stays stuck fails on Tuesday.
    assert sync.health_problems(Counter(), "2026-12-24", at(2026, 12, 28, 23)) == []
    assert sync.health_problems(Counter(), "2026-12-24", at(2026, 12, 29, 4, 48)) == [
        "newest extracted posted_date 2026-12-24 is 1.2 days behind (limit 1)"]
    # During the holiday, across New Year, and a newest date still in progress.
    assert sync.posted_lag_days("2026-12-24", at(2026, 12, 25, 12)) == 0
    assert sync.posted_lag_days("2026-12-31", at(2027, 1, 4, 12)) == 0.5
    assert sync.posted_lag_days("2026-12-25", at(2026, 12, 25, 12)) == -0.5
    d = dt.date
    assert sync.federal_holidays(2026) == {
        d(2026, 1, 1), d(2026, 1, 19), d(2026, 2, 16), d(2026, 5, 25), d(2026, 6, 19), d(2026, 7, 3), d(2026, 7, 4),
        d(2026, 9, 7), d(2026, 10, 12), d(2026, 11, 11), d(2026, 11, 26), d(2026, 12, 25)}
    # January 1, 2028 is a Saturday, observed on Friday, December 31, 2027.
    assert d(2027, 12, 31) in sync.federal_holidays(2027) and d(2027, 12, 31) not in sync.federal_holidays(2028)


def test_status_json_reports_ok_false_with_every_problem(monkeypatch, tmp_path: Path) -> None:
    sync = _load(monkeypatch, tmp_path)
    monkeypatch.setattr(sync, "BASE_DIR", tmp_path)
    monkeypatch.setattr(sync, "DB_PATH", tmp_path / "state.sqlite")
    uploads = []
    monkeypatch.setattr(sync, "upload_to_r2", lambda *a, **k: uploads.append(a[4]) or True)
    conn = sync.init_db()
    today = dt.datetime.now(dt.timezone.utc).date()
    # 14 days: late on any date, since weekends and federal holidays do not count toward the age.
    conn.execute("INSERT INTO notices (notice_id, posted_date, files_extracted, gz_bytes) VALUES ('a', ?, 2, 1000)",
                 ((today - dt.timedelta(days=14)).isoformat(),))
    conn.commit()
    stats = Counter(notices_seen=10, notices_changed=4, s3_head_refused=7, s3_head_http_500=4)
    payload = sync.write_sync_status(None, "acct", "bucket", "tok", conn, days_window=7, stats=stats)
    assert payload["ok"] is False
    assert payload["last_run_changed"] == 4 and payload["last_run_s3_head_refused"] == 7
    assert payload["newest_posted_date"] == (today - dt.timedelta(days=14)).isoformat()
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


# December 2026 sweep: 509 cached PDFs (mostly wage determinations) had a text layer of glyph codes from
# fonts with no character map, about 45,000 characters of \x01\x02\x03..., served as status "ok".
GLYPH_CODES = "\x00\x01\n\x02\x03\x04\x05\x06\x07\x03\x02\x00\x08\t\x00\x0b\x04\x03\x00\x0c\x03\x07\x03\x02\r\x05\x0e\x0b\x07" * 20
WD_OCR = "REGISTER OF WAGE DETERMINATIONS UNDER THE SERVICE CONTRACT ACT. Wage Determination No.: 2015-5689"


def test_unreadable_text_layer_goes_to_ocr(monkeypatch, tmp_path: Path) -> None:
    sync = _load(monkeypatch, tmp_path)
    text, n_pages, scanned, status = _extract(sync, monkeypatch, [GLYPH_CODES, GLYPH_CODES], WD_OCR)
    assert (n_pages, scanned, status) == (2, 2, "ok_ocr")
    assert WD_OCR in text and "\x02" not in text and "\x03" not in text


def test_unreadable_pages_are_never_kept_as_text(monkeypatch, tmp_path: Path) -> None:
    sync = _load(monkeypatch, tmp_path)
    for ocr_available in (True, False):
        # Every page unreadable and OCR got nothing: no text, never "ok".
        text, _pages, _scanned, status = _extract(sync, monkeypatch, [GLYPH_CODES], "", ocr_available)
        assert status == "needs_ocr" and "\x02" not in text
        # One readable page, one unreadable one OCR could not read: the file says it is partial.
        body = "SECTION C - PERFORMANCE WORK STATEMENT. The contractor shall provide all labor and materials."
        text, _pages, _scanned, status = _extract(sync, monkeypatch, [body, GLYPH_CODES], "", ocr_available)
        assert status == "partly_unreadable" and body in text and "\x02" not in text
        assert "Unreadable text (a font with no character map) on page 2 was not recovered" in text


def test_symbol_font_text_is_shifted_back_to_ascii(monkeypatch, tmp_path: Path) -> None:
    sync = _load(monkeypatch, tmp_path)
    symbol = "".join(chr(0xF000 + ord(c)) if c != "\n" else c for c in "SEE ADDENDUM IS CHECKED\nPAYMENT WILL BE MADE BY CODE")
    text, _pages, scanned, status = _extract(sync, monkeypatch, [symbol], "")
    assert (scanned, status) == (0, "ok") and "SEE ADDENDUM IS CHECKED" in text
    # A few symbol bullets or check boxes in ordinary text stay as they are.
    assert sync.fix_symbol_font_text("\uf0b7 Item one is a long line of text") == "\uf0b7 Item one is a long line of text"


def test_readable_text_with_stray_codes_stays_ok(monkeypatch, tmp_path: Path) -> None:
    sync = _load(monkeypatch, tmp_path)
    # Some fonts map the space to glyph 3: a few \x03 in real words are not glyph codes.
    page = ("4.\x03 Statutory Authority Permitting Other than Full and Open Competition: 41 U.S.C. 3304(a)(1). "
            "The contractor shall provide all labor, materials and equipment. ____________ Signature ______")
    text, _pages, scanned, status = _extract(sync, monkeypatch, [page], "")
    assert (scanned, status) == (0, "ok") and "Statutory Authority" in text


def test_cached_unreadable_pdfs_are_re_extracted(monkeypatch, tmp_path: Path) -> None:
    sync = _load(monkeypatch, tmp_path)
    cached = f"--- Page 1 ---\n{WD_OCR}\n\n--- Page 2 ---\n{GLYPH_CODES}"
    assert sync.is_stale_unreadable_blob(".pdf", "ok", cached)
    assert sync.is_stale_unreadable_blob(".PDF", "ok_ocr", cached)
    assert not sync.is_stale_unreadable_blob(".pdf", "ok_ocr", f"--- Page 1 ---\n{WD_OCR}")
    # OCR of a drawing can be mostly symbols but has no control characters: not re-extracted (no loop).
    assert not sync.is_stale_unreadable_blob(".pdf", "ok_ocr", "--- Page 1 ---\n| ae NR 18 2 Slo [Bly _\u2014 0 : yt | \u2014 | | | i & \u00a9 ale e")
    assert not sync.is_stale_unreadable_blob(".pdf", "needs_ocr", cached)
    assert not sync.is_stale_unreadable_blob(".docx", "ok", cached)


def _docx_bytes(body_xml: str) -> bytes:
    import io
    import zipfile
    doc = ('<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main" '
           'xmlns:mc="http://schemas.openxmlformats.org/markup-compatibility/2006"><w:body>'
           f'{body_xml}</w:body></w:document>')
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("word/document.xml", doc)
    return buf.getvalue()


def test_docx_text_boxes_are_extracted(monkeypatch, tmp_path: Path) -> None:
    # December 2026 sweep: an SF-30 amendment converted from PDF keeps its text in text boxes; python-docx
    # reads only body paragraphs and tables, so it was served as "ok" with over half its words missing.
    sync = _load(monkeypatch, tmp_path)
    box = ('<w:p><w:r><w:t>Body paragraph</w:t></w:r><w:r><mc:AlternateContent><mc:Choice><w:drawing><w:txbxContent>'
           '<w:p><w:r><w:t>9A. AMENDMENT OF SOLICITATION NUMBER</w:t></w:r></w:p>'
           '<w:p><w:r><w:t>W912DY-27-R-0003</w:t></w:r></w:p>'
           '</w:txbxContent></w:drawing></mc:Choice><mc:Fallback><w:pict><w:txbxContent>'
           '<w:p><w:r><w:t>9A. AMENDMENT OF SOLICITATION NUMBER</w:t></w:r></w:p>'
           '</w:txbxContent></w:pict></mc:Fallback></mc:AlternateContent></w:r></w:p>'
           '<w:sdt><w:sdtContent><w:p><w:r><w:t>Text in a content control</w:t></w:r></w:p></w:sdtContent></w:sdt>')
    extra = sync.docx_uncovered_paragraphs(_docx_bytes(box), {"Body paragraph"})
    assert extra == ["9A. AMENDMENT OF SOLICITATION NUMBER", "W912DY-27-R-0003", "Text in a content control"]
    assert sync.docx_uncovered_paragraphs(b"not a zip", set()) == []


def test_cached_pdfs_with_pages_never_ocred_are_re_extracted(monkeypatch, tmp_path: Path) -> None:
    # Before December 21, 2026 image-less pages with no text were dropped without OCR: a 110-page
    # solicitation kept 2 pages and was cached as "ok" (768 cached PDFs had pages OCR never tried).
    sync = _load(monkeypatch, tmp_path)
    two_pages = "--- Page 1 ---\nSOLICITATION, OFFER AND AWARD\n\n--- Page 2 ---\nSECTION B"
    assert sync.pages_never_read(110, 0, two_pages) == 108
    # The current extractor counts every page it tried to OCR, blank ones included: nothing to redo.
    assert sync.pages_never_read(3, 1, two_pages) == 0
    assert sync.pages_never_read(0, 0, two_pages) == 0 and sync.pages_never_read(5, 0, "") == 0
    # What a re-extraction stores for the same file never looks stale again (no loop).
    text, n_pages, scanned, _status = _extract(sync, monkeypatch, ["SOLICITATION, OFFER AND AWARD " * 3, "", ""], "")
    assert sync.pages_never_read(n_pages, scanned, text) == 0


def test_ocr_that_does_not_finish_is_not_a_blank_page(monkeypatch, tmp_path: Path) -> None:
    # December 2026 sweep: a 30-page drawing set lost pages 1-5 to OCR page timeouts and stayed "ok_ocr";
    # a timed-out page looked the same as a blank one.
    sync = _load(monkeypatch, tmp_path)
    monkeypatch.setattr(sync.pymupdf, "open", lambda **_kw: _Doc(_Page(t) for t in ["", "", ""]), raising=False)
    monkeypatch.setattr(sync, "OCR_AVAILABLE", True)
    answers = {b"png": iter(["SHEET 1 GENERAL NOTES", None, ""])}
    monkeypatch.setattr(sync, "ocr_png_bytes", lambda png, _timeout=20: next(answers[png]))
    monkeypatch.setattr(sync, "OCR_WORKERS", 1)
    q = _Queue()
    sync._extract_pdf(b"%PDF", q)
    _kind, (text, _pages, _scanned, status) = q.items[-1]
    assert status == "ok_ocr_partial"
    assert "OCR did not finish on page 2" in text and "time budget" not in text
    # A blank page (OCR finished, no text) is not reported.
    assert "page 3" not in text
    # Text-layer pages plus a page OCR could not finish: partial, not "ok".
    body = "SECTION C - PERFORMANCE WORK STATEMENT. The contractor shall provide all labor and materials."
    text, _pages, _scanned, status = _extract(sync, monkeypatch, [body, ""], None)
    assert status == "partly_unreadable" and "OCR did not finish on page 2" in text


def test_docx_with_no_text_is_never_ok(monkeypatch, tmp_path: Path) -> None:
    # December 2026 sweep: 65 DOCX files were cached as "ok" with 0 chars (VA SF-30 amendments whose text is all in
    # text boxes, now read); a DOCX that still yields no text (only pictures) is never "ok".
    sync = _load(monkeypatch, tmp_path)
    monkeypatch.setattr(sync, "Document", lambda _f: types.SimpleNamespace(paragraphs=[], tables=[]))
    text, _p, _s, status = sync._extract_text_inner(_docx_bytes('<w:p><w:r><w:drawing/></w:r></w:p>'), "Signed letter.docx")
    assert text == "" and status == "no_text_extracted"
    text, _p, _s, status = sync._extract_text_inner(b"  \r\n", "notes.txt")
    assert status == "no_text_extracted"
    text, _p, _s, status = sync._extract_text_inner(b"Questions and answers", "qa.txt")
    assert status == "ok"


# December 2026 sweep, round 3: 197 dynamic (XFA) forms (DD 254s, CDRLs, Q&As) and ~110 PDF portfolios (DLA RFQs,
# CDRLs, drawing sets) were cached as "ok" with only the viewer's "open this in Adobe Reader" message as text.
XFA_PLACEHOLDER = ("Please wait... \n  \nIf this message is not eventually replaced by the proper contents of the document, your PDF \n"
                   "viewer may not be able to display this type of document. \n  \nYou can upgrade to the latest version of Adobe Reader")
PORTFOLIO_PLACEHOLDER = "For the best experience, open this PDF portfolio in  \nAcrobat X or Adobe Reader X, or later.  \nGet Adobe Reader Now!"
XFA_TEMPLATE = (b'<template xmlns="http://www.xfa.org/schema/xfa-template/3.6/"><subform name="form1">'
                b'<draw><value><text>CONTRACT DATA REQUIREMENTS LIST</text></value></draw>'
                b'<field name="dataItemNum"><caption><value><text>2. TITLE OF DATA ITEM</text></value></caption>'
                b'<items><text>should not appear</text></items><validate><message><text>nor this</text></message></validate></field>'
                b'<draw><value><exData contentType="text/html"><body xmlns="http://www.w3.org/1999/xhtml"><p>Instructions for '
                b'<span>completing</span> the form.</p></body></exData></value></draw></subform></template>')
XFA_DATASETS = (b'<xfa:datasets xmlns:xfa="http://www.xfa.org/schema/xfa-data/1.0/"><xfa:data><form1>'
                b'<dataItemNum>A001</dataItemNum><titleDataItem>TEST/INSPECTION REPORTS</titleDataItem><blank/></form1></xfa:data>'
                b'<dd:dataDescription xmlns:dd="http://ns.adobe.com/data-description/"><form1><x>schema only</x></form1></dd:dataDescription>'
                b'</xfa:datasets>')


class _XfaDoc(_Doc):
    def pdf_catalog(self) -> int:
        return 1

    def xref_get_key(self, _xref: int, key: str):
        assert key == "AcroForm/XFA"
        return "array", "[(xdp:xdp)9 0 R(template)10 0 R(datasets)11 0 R(</xdp:xdp>)12 0 R]"

    def xref_stream(self, xref: int) -> bytes:
        return {10: XFA_TEMPLATE, 11: XFA_DATASETS}[xref]


def test_xfa_form_text_is_read_instead_of_the_viewer_message(monkeypatch, tmp_path: Path) -> None:
    sync = _load(monkeypatch, tmp_path)
    monkeypatch.setattr(sync.pymupdf, "open", lambda **_kw: _XfaDoc([_Page(XFA_PLACEHOLDER)]), raising=False)
    monkeypatch.setattr(sync, "OCR_AVAILABLE", True)
    monkeypatch.setattr(sync, "ocr_png_bytes", lambda _png, _timeout=20: "Please wait...")
    q = _Queue()
    sync._extract_pdf(b"%PDF", q)
    _kind, (text, n_pages, scanned, status) = q.items[-1]
    assert (n_pages, scanned, status) == (1, 0, "ok")
    assert "CONTRACT DATA REQUIREMENTS LIST" in text and "2. TITLE OF DATA ITEM" in text
    assert "Instructions for completing the form." in text
    assert "dataItemNum: A001" in text and "titleDataItem: TEST/INSPECTION REPORTS" in text
    assert "should not appear" not in text and "nor this" not in text and "schema only" not in text
    assert "not eventually replaced" not in text
    # What is stored never looks stale again (no re-extraction loop).
    assert sync.pages_never_read(n_pages, scanned, text) == 0
    assert not sync.is_stale_placeholder_blob(".pdf", status, text)


def test_placeholder_only_pdf_is_never_ok(monkeypatch, tmp_path: Path) -> None:
    sync = _load(monkeypatch, tmp_path)
    # A portfolio cover (or an XFA form whose XFA cannot be read): no content, never "ok", and OCR is not
    # spent reading the same message off the page.
    calls = []
    for ocr_available in (True, False):
        monkeypatch.setattr(sync, "ocr_png_bytes", lambda _png, _timeout=20: calls.append(1) or "Get Adobe Reader Now!")
        text, n_pages, scanned, status = _extract(sync, monkeypatch, [PORTFOLIO_PLACEHOLDER], "x", ocr_available)
        assert status == "no_text_extracted" and scanned == 0 and "Get Adobe Reader" not in text
        assert sync.pages_never_read(n_pages, scanned, text) == 0 and not sync.is_stale_placeholder_blob(".pdf", "ok", text)
    # A placeholder page among real pages: the file is partial, not "ok".
    body = "SECTION C - PERFORMANCE WORK STATEMENT. The contractor shall provide all labor and materials."
    text, n_pages, scanned, status = _extract(sync, monkeypatch, [body, XFA_PLACEHOLDER], "")
    assert status == "partly_unreadable" and body in text and "Adobe Reader (a dynamic form or PDF portfolio)" in text
    assert sync.pages_never_read(n_pages, scanned, text) == 0


def test_cached_placeholder_pdfs_are_re_extracted(monkeypatch, tmp_path: Path) -> None:
    sync = _load(monkeypatch, tmp_path)
    assert sync.is_stale_placeholder_blob(".pdf", "ok", f"--- Page 1 ---\n{XFA_PLACEHOLDER}")
    assert sync.is_stale_placeholder_blob(".PDF", "ok", f"--- Page 1 ---\n{PORTFOLIO_PLACEHOLDER}")
    assert sync.is_stale_placeholder_blob(".pdf", "ok", f"--- Page 1 ---\nSECTION C\n\n--- Page 2 ---\n{PORTFOLIO_PLACEHOLDER}")
    assert not sync.is_stale_placeholder_blob(".pdf", "no_text_extracted", f"--- Page 1 ---\n{PORTFOLIO_PLACEHOLDER}")
    assert not sync.is_stale_placeholder_blob(".pdf", "ok", "--- Page 1 ---\nSECTION C - STATEMENT OF WORK")
    # A long document that merely quotes the message is not a placeholder.
    assert not sync.is_stale_placeholder_blob(".pdf", "ok", "--- Page 1 ---\n" + "Requirements. " * 200 + XFA_PLACEHOLDER)


class _PortfolioDoc:
    def __init__(self, members: dict[str, bytes], collection: bool = True) -> None:
        self.members, self.collection = list(members.items()), collection

    def pdf_catalog(self) -> int:
        return 1

    def xref_get_key(self, _xref: int, key: str):
        assert key == "Collection"
        return ("dict", "<</View/D>>") if self.collection else ("null", "null")

    def embfile_count(self) -> int:
        return len(self.members)

    def embfile_info(self, i: int) -> dict:
        return {"filename": self.members[i][0], "ufilename": self.members[i][0]}

    def embfile_get(self, i: int) -> bytes:
        return self.members[i][1]

    def close(self) -> None:
        pass


def test_pdf_portfolio_documents_are_extracted(monkeypatch, tmp_path: Path) -> None:
    sync = _load(monkeypatch, tmp_path)
    docs = {
        b"%PDF portfolio": _PortfolioDoc({"SPRTA1-27-Q-2486_Signed.pdf": b"%PDF rfq", "CDRLs.zip": b"PK zip", "drawing.dwg": b"x",
                                          "Inner portfolio.pdf": b"%PDF inner"}),
        b"%PDF inner": _PortfolioDoc({"QAP E12.pdf": b"%PDF qap"}),
        b"%PDF rfq": _PortfolioDoc({}, collection=False),
        b"%PDF qap": _PortfolioDoc({"attached.txt": b"x"}, collection=False),  # an ordinary PDF with an attachment
        b"%PDF empty": _PortfolioDoc({"drawing.dwg": b"x"}),
    }
    monkeypatch.setattr(sync.pymupdf, "open", lambda stream, filetype: docs[stream], raising=False)
    real_zip = sync.zipfile.ZipFile

    class _Zip:
        def __init__(self, _f) -> None:
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a) -> None:
            pass

        def infolist(self):
            return [types.SimpleNamespace(filename="CDRL A001.pdf", file_size=8, is_dir=lambda: False)]

        def read(self, _info) -> bytes:
            return b"%PDF rfq"

    monkeypatch.setattr(sync.zipfile, "ZipFile", _Zip)
    assert sync.unpack_recursive(b"%PDF portfolio", "SPRTA1-27-Q-2486.pdf") == [
        ("SPRTA1-27-Q-2486.pdf/SPRTA1-27-Q-2486_Signed.pdf", b"%PDF rfq"),
        ("SPRTA1-27-Q-2486.pdf/CDRLs.zip/CDRL A001.pdf", b"%PDF rfq"),
        ("SPRTA1-27-Q-2486.pdf/Inner portfolio.pdf/QAP E12.pdf", b"%PDF qap"),
    ]
    monkeypatch.setattr(sync.zipfile, "ZipFile", real_zip)
    # Ordinary PDFs (even with attachments) are extracted as themselves; a portfolio with nothing
    # extractable inside is kept, so its placeholder page is labeled as having no text.
    assert sync.unpack_recursive(b"%PDF rfq", "RFQ.pdf") == [("RFQ.pdf", b"%PDF rfq")]
    assert sync.unpack_recursive(b"%PDF qap", "QAP.pdf") == [("QAP.pdf", b"%PDF qap")]
    assert sync.unpack_recursive(b"%PDF empty", "Drawings.pdf") == [("Drawings.pdf", b"%PDF empty")]


def test_links_that_fail_for_a_temporary_reason_are_named_in_the_bundle(monkeypatch, tmp_path: Path) -> None:
    # December 2026 sweep: a link whose HEAD or download failed for a temporary reason (5xx, 429, network
    # error) was left out of both files and skipped, so the uploaded bundle (and the hosted answer) read as
    # complete until a later run happened to succeed; after 7 days it was never retried.
    import gzip

    sync = _load(monkeypatch, tmp_path)
    monkeypatch.setattr(sync, "BASE_DIR", tmp_path)
    monkeypatch.setattr(sync, "DB_PATH", tmp_path / "state.sqlite")
    monkeypatch.setattr(sync, "LOCK_PATH", tmp_path / "sync.lock")
    monkeypatch.setattr(sync, "SCRATCH_ROOT", tmp_path / "scratch")
    monkeypatch.setattr(sync, "MIN_REQUEST_INTERVAL", 0.0)
    monkeypatch.setattr(sync.time, "sleep", lambda _s: None)
    for k, v in {"SAM_API_KEY": "k", "CLOUDFLARE_API_TOKEN": "t", "CLOUDFLARE_ACCOUNT_ID": "a"}.items():
        monkeypatch.setenv(k, v)
    links = ["https://sam.gov/file/ok", "https://sam.gov/file/head500", "https://sam.gov/file/dl503", "https://sam.gov/file/boom"]
    opp = {"noticeId": "n1", "resourceLinks": links, "postedDate": dt.date.today().isoformat(), "type": "Solicitation"}
    monkeypatch.setattr(sync, "fetch_window_notices", lambda *a, **k: iter([opp]))
    monkeypatch.setattr(sync, "extract_text_from_bytes", lambda data, name: ("Statement of work", 0, 0, "ok"))
    monkeypatch.setattr(sync, "prune_old_attachments", lambda *a, **k: 0)
    monkeypatch.setattr(sync, "write_sync_status", lambda *a, **k: {"ok": True})
    uploads: dict[str, bytes] = {}
    monkeypatch.setattr(sync, "upload_to_r2", lambda _c, _a, _b, _t, key, payload, **_k: uploads.__setitem__(key, payload) or True)

    class Resp:
        def __init__(self, status: int, headers: dict | None = None, content: bytes = b"") -> None:
            self.status_code, self.headers, self.content = status, headers or {}, content

    class Client:
        def __init__(self, *a, **k) -> None:
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a) -> None:
            return None

        def head(self, url: str):
            if url.endswith("head500"):
                return Resp(500)
            if url.endswith("boom"):
                raise ConnectionError("reset")
            return Resp(200, {"content-disposition": f'attachment; filename="{url.rsplit("/", 1)[-1]}.txt"'})

        def get(self, url: str, **_k):
            return Resp(503) if url.endswith("dl503") else Resp(200, {}, b"Statement of work")

    monkeypatch.setattr(sync.httpx, "Client", Client, raising=False)
    sync.run_sync(7)
    bundle = json.loads(gzip.decompress(uploads["notices/n1.json.gz"]))
    assert [f["filename"] for f in bundle["files"]] == ["ok.txt"]
    assert sorted((s.get("url_idx"), s["status"]) for s in bundle["skipped"]) == [
        (1, "transient_head_http_500"), (2, "transient_dl_http_503"), (3, "transient_error:ConnectionError")]
    # Still retried: the notice is kept as incomplete (so it is pruned at 90 days, not orphaned) with no
    # links hash, so the next search reads it again, and it is on the retry queue for after 7 days.
    db = sqlite3.connect(tmp_path / "state.sqlite")
    assert db.execute("SELECT complete, links_hash FROM notices").fetchall() == [(0, None)]
    assert db.execute("SELECT notice_id, reason, state FROM requeue").fetchall() == [("n1", "transient", "pending")]
