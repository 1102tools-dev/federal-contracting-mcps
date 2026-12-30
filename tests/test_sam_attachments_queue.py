"""The SAM attachments job's retry queue and the file types it reads (deploy/origin/sam-attachments/sync.py).

December 2026 sweep: the job never went back to files it had already processed. Files cached as empty,
unreadable, partly read, placeholder-only or needing OCR, or with a type the extractor learned later, stayed
that way until the 90-day prune; a notice stopped by the 180 s per-notice limit restarted at link 0 every run
and was never retried after 7 days. These tests cover the queue, the resume and the extraction fixes.
"""
from __future__ import annotations

import ast
import base64
import datetime as dt
import gzip
import importlib.util
import io
import json
import re
import sqlite3
import sys
import types
import zipfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SYNC = ROOT / "deploy/origin/sam-attachments/sync.py"


def _load(monkeypatch, tmp_path: Path):
    # Extraction libraries the tests do not exercise are stubbed; olefile and xlrd are real when installed.
    for name in ("pymupdf", "httpx", "docx", "openpyxl"):
        module = types.ModuleType(name)
        module.Document = module.Client = module.Headers = object
        monkeypatch.setitem(sys.modules, name, module)
    monkeypatch.setenv("SAM_ATTACHMENTS_DIR", str(tmp_path))
    spec = importlib.util.spec_from_file_location("sam_attachments_sync_q", SYNC)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "BASE_DIR", tmp_path)
    monkeypatch.setattr(module, "DB_PATH", tmp_path / "state.sqlite")
    monkeypatch.setattr(module, "LOCK_PATH", tmp_path / "sync.lock")
    monkeypatch.setattr(module, "SCRATCH_ROOT", tmp_path / "scratch")
    monkeypatch.setattr(module.time, "sleep", lambda _s: None)
    return module


# A Word 97-2003 document and an Excel 97-2003 workbook (made for these tests; no personal metadata).
SOW_DOC = gzip.decompress(base64.b64decode(
    "H4sIAAAAAAAC/+2cOUwUURjH/zu7rIAcAwiueK1H1EQlGDWxMAaCeKGwComtCMthdoEoqHQ0JpYYCxsTj8TKxGg0tqKFnUdjoRWW"
    "JhrRjkLG//fmLSwgshgPkO9Hvnn3wXtv3nxvMt++flU0fOtB+XtMYR+CGPNyEE6LC1DWpQIusMHGjXmeJ1FRiqcsKD7eeWondKT4"
    "iT/LRZzUgEz8TUoBWglmoEwyoPGiLzH8HM8rnNWfImGut23oNmZH8ixD5jym5FGeWTfFZ1nR+Hd84i0VdSbC7yilUOY7L6esI0WZ"
    "/zSiFjVowmE0oJ5P8BrKdkoj46optThGqacvyhwHeD1J9wTqkM+4DsQZ04JudKEXZ9FMfy9DZxl7jqnN3McT9Pcwphvn0YlWU+IM"
    "U7oY8vN2mnxSIs6Q5Gqh7xwq2Ibyh7HP+VEdiUVCXsORII5Tao5EJvS8Dzow/wnUyfOfb0JepXMqNBgeyh7JjebHCgeK7pcMl7qR"
    "qvJJmcfnX1mUBHQIFjfFKEQul0EnXQdB87cLqPriOeJye6g3OlrS6GiAY07Z8uiQx0jMPkqSh3JC0+vei+qqr94turIr7adO18Za"
    "+lhPL7W9GP2iMbabaw+1xSj1S1+TnErMvieQ90zmanetUJoGk5Xmlw3NcScV9t9kSYGD4cGMln0TByVpFNEoByGOC3RPsINJo7wC"
    "u1mPk5GK3c8yp1lSBnBnhq1XjyvGmff4EHuZoAId5xCKEt3MHh+lr52D22te0IVQmX05gpHX7HiHqfNdXWKTyPTdIGDCIQTdwLTY"
    "VEw0iBFX76Jf5E54aMkjPMIAiit/f+2yNtdP3Jacp2wdckVRFEVRFEVZzIzxRB3KnX66lJjhSze+jjZ0uHevZGPr5odv5YwSsWki"
    "rj1kfPim46goiqIoiqIoiqIoC/X877x58eZ6xUr36jWe/7eN3tPzv6IoiqIoiqIoiqIsTAL2DB+E/3G8fEUvX8ovgf+7Djl0cylL"
    "4Vs3i0VmAaXQphdBbAiAEvjW92KpXkZZbtNX0BWTo5WUVZTVlDWUtTZdZH2af0x/kuGvIgYN3cYeo9ba8PbPaf2UISuQqkvWUDjH"
    "N4kY8pMP/KjMRsqA9e9AE5pxGgnEf2n9FnD1pv8/mZQxn8Fbq4WTxrqlFfvptqDPGHz8yAJlJsrhBOQemkv7SGs/C42m1aSxhunH"
    "YbbeNm5xI2Yc3cbYZCa2sH3H3ruZtu9Oan/qfz63/uxh+3Md/0ha+4qiKMq/4TuUzvfhAEwAAA=="))
PRICING_XLS = gzip.decompress(base64.b64decode(
    "H4sIAAAAAAAC/+1YT0gUURj/vdlZ1910Xdc10EAWITPzoHbpotN/KWpZgzAiqFWHGpRZmV0Su2TZniIIOhVdBC9drC79oYK6dQiM"
    "OgRBsFu3OgUFHXSn730zU1oeXCgpmd/wvve979/7Zt6/mXk5X1+cudtcwi/oQwBlO4yqJTJBJew1YiC9bUvWq6up2D7+K4SraSCr"
    "gnhU+yIkx1COdwkK7qjPiALvqZzAOFJZU0+uIXZzDhkhc+glKnCTJFE0cVZxpsNMG5jeZsvHTHey5ArTXrItiuOY11IdO9xZfExp"
    "ZV0UMu599nnLkm404rmcxeevCsc2iF2WkRn7NxUtag1mQePWr5u6lRkrIkEDOIuvdhL44q3Up0lfvrZyAZJ/Wy4PrSC/pqjAFOxT"
    "PMELqEVYlZog9hw6kMotQOc9VRaSS9kGYK+eG7aM8byRNQPAQH4yAhw1jXwybRnDOtl1dXV1NwAHMyTMymmSzOnWWdLlHGVPFBg0"
    "zJHsRHIikztjmKcjcmPnjSC2bCOo5QVSQ3QEdczX8zKJUUoLtz6/OjyU1k6yZIqTdI6IzfKuYOOC9CDnKGsCTKWmgz22Mb3IUTcx"
    "38w0QXdPdVu60WX2T7PNJda2UT/bGa+1LUv4duILnwYetBQ+aFuJn+svnUvMvdFm0EpH1gj5y2sanaJT3Lgu8VDzauFuJ++YNv22"
    "tVQrMTd32z0H67CICLP1TJ2WfDriR0txn5XTClAr4MYSK8QSHEt17QXHClLrCeUmOFYPW1xuD1McGUVZIYrCNlVuFGe8Qm4UhaPE"
    "2eJjQGbUp8RxT7rQhvkTEfjw4cOHDx8+fPhYxxD8quq8nqv86eG8+ofc/zqLVMr+b5J1iyPI0pWnD9N9MKm2MFnR/NmIoPBiiVX6"
    "eP8LJQapdwujGOI8Riuev/RhI5bez6odY39uCVXaf7mSPP9y/98BwcsJEwAWAAA="))


def _pptx_bytes() -> bytes:
    ns = 'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main"'
    slide = (f'<p:sld {ns}><p:cSld><p:spTree><p:sp><p:txBody><a:p><a:r><a:t>Industry Day Briefing</a:t></a:r></a:p>'
             '<a:p><a:r><a:t>Period of performance: </a:t></a:r><a:r><a:t>five years</a:t></a:r></a:p></p:txBody></p:sp>'
             '</p:spTree></p:cSld></p:sld>')
    slide2 = (f'<p:sld {ns}><p:cSld><p:spTree><p:graphicFrame><a:graphic><a:graphicData><a:tbl><a:tr><a:tc><a:txBody>'
              '<a:p><a:r><a:t>Questions due 15 January</a:t></a:r></a:p></a:txBody></a:tc></a:tr></a:tbl></a:graphicData>'
              '</a:graphic></p:graphicFrame></p:spTree></p:cSld></p:sld>')
    notes = f'<p:notes {ns}><p:cSld><p:spTree><p:sp><p:txBody><a:p><a:r><a:t>Mention the site visit</a:t></a:r></a:p></p:txBody></p:sp></p:spTree></p:cSld></p:notes>'
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("[Content_Types].xml", "<Types/>")
        zf.writestr("ppt/presentation.xml", "<p:presentation/>")
        zf.writestr("ppt/slides/slide2.xml", slide2)
        zf.writestr("ppt/slides/slide1.xml", slide)
        zf.writestr("ppt/notesSlides/notesSlide1.xml", notes)
    return buf.getvalue()


RTF = (b"{\\rtf1\\ansi\\ansicpg1252\\deff0{\\fonttbl{\\f0\\fswiss Helvetica;}}{\\colortbl;\\red255\\green0\\blue0;}"
       b"{\\*\\generator Riched20 10.0;}{\\info{\\author Someone}}\\pard\\f0\\fs24 SECTION C \\endash  STATEMENT OF WORK\\par "
       b"The contractor shall provide caf\\'e9 services.\\par\\pard Unicode \\u8212? dash.\\par}")


# --- File types ----------------------------------------------------------------------------------------------

def test_old_office_pptx_and_rtf_are_extracted(monkeypatch, tmp_path: Path) -> None:
    # December 2026: 145 .doc, 41 .xls and 125 .pptx were never read, and .rtf files were stored as raw RTF codes "ok".
    pytest.importorskip("olefile")
    pytest.importorskip("xlrd")
    sync = _load(monkeypatch, tmp_path)
    text, _p, _s, status = sync._extract_text_inner(SOW_DOC, "Attachment 1 SOW.doc")
    assert status == "ok" and "SECTION C - STATEMENT OF WORK" in text and "janitorial services" in text
    text, _p, _s, status = sync._extract_text_inner(PRICING_XLS, "Pricing.xls")
    assert status == "ok" and "=== Sheet: CLINs ===" in text and "0001 | Janitorial services | 12 | 1500.5" in text
    text, _p, _s, status = sync._extract_text_inner(_pptx_bytes(), "Briefing.pptx")
    assert status == "ok"
    assert text.index("=== Slide 1 ===") < text.index("=== Slide 2 ===")
    assert "Period of performance: five years" in text and "Questions due 15 January" in text and "Mention the site visit" in text
    text, _p, _s, status = sync._extract_text_inner(RTF, "Letter.rtf")
    assert status == "ok"
    assert text == "SECTION C \u2013 STATEMENT OF WORK\nThe contractor shall provide caf\u00e9 services.\nUnicode \u2014 dash."
    # Old PowerPoint (.ppt) has no safe pure-Python reader: labeled, never "ok".
    assert sync._extract_text_inner(sync._OLE_MAGIC + b"\x00" * 600, "Old.ppt")[3] == "legacy_office_skipped:.ppt"


def test_word_piece_table_handles_compressed_text_and_fields(monkeypatch, tmp_path: Path) -> None:
    sync = _load(monkeypatch, tmp_path)
    body = "Hello\x13 HYPERLINK \"x\" \x14World\x15\rCell A\x07Cell B\x07\x07"
    word = bytearray(0x400)
    word[2:4] = (0x00C1).to_bytes(2, "little")
    word[0x200:0x200 + len(body)] = body.encode("cp1252")
    # One compressed (8-bit) piece starting at byte 0x200.
    plc = (0).to_bytes(4, "little") + len(body).to_bytes(4, "little") + b"\x00\x00" + ((0x200 * 2) | 0x40000000).to_bytes(4, "little") + b"\x00\x00"
    clx = b"\x02" + len(plc).to_bytes(4, "little") + plc
    table = b"\x00" * 16 + clx
    word[0x01A2:0x01AA] = (16).to_bytes(4, "little") + len(clx).to_bytes(4, "little")
    assert sync.word97_text(bytes(word), table) == "HelloWorld\nCell A | Cell B"
    old = bytearray(word)
    old[2:4] = (0x0065).to_bytes(2, "little")
    with pytest.raises(sync.OldWordFormat):
        sync.word97_text(bytes(old), table)


def test_legacy_readers_missing_are_labeled_not_ok(monkeypatch, tmp_path: Path) -> None:
    sync = _load(monkeypatch, tmp_path)
    monkeypatch.setitem(sys.modules, "olefile", None)  # import fails
    monkeypatch.setitem(sys.modules, "xlrd", None)
    assert sync._extract_text_inner(SOW_DOC, "SOW.doc")[3] == "legacy_office_skipped:.doc"
    assert sync._extract_text_inner(PRICING_XLS, "Pricing.xls")[3] == "legacy_office_skipped:.xls"


def test_renamed_files_are_read_by_their_real_type(monkeypatch, tmp_path: Path) -> None:
    # December 2026: 47 .docx and 25 .xlsx failed as BadZipFile; some were old-format files renamed.
    pytest.importorskip("olefile")
    pytest.importorskip("xlrd")
    sync = _load(monkeypatch, tmp_path)
    text, _p, _s, status = sync._extract_text_inner(SOW_DOC, "SOW.docx")
    assert status == "ok" and "STATEMENT OF WORK" in text
    text, _p, _s, status = sync._extract_text_inner(PRICING_XLS, "Pricing.xlsx")
    assert status == "ok" and "Window washing" in text
    assert sync._extract_text_inner(RTF, "Letter.doc")[3] == "ok"
    assert sync.real_ext(_pptx_bytes(), ".ppt") == ".pptx"
    assert sync.real_ext(b"<html><table><tr><td>1</td></tr></table></html>", ".xls") == ".html"
    assert sync.real_ext(SOW_DOC, ".pdf") == ".doc" and sync.real_ext(b"%PDF-1.7", ".docx") == ".pdf"
    # Real types the sniffer reports for nameless files.
    assert sync.sniff_ext(PRICING_XLS) == ".xls" and sync.sniff_ext(SOW_DOC) == ".doc"


def test_a_dot_without_a_type_is_not_an_extension(monkeypatch, tmp_path: Path) -> None:
    # December 2026: "Amendment No. 1" skipped type detection and was cached as unsupported_ext:. 1.
    sync = _load(monkeypatch, tmp_path)
    assert sync.plausible_ext("Amendment No. 1") == "" and sync.plausible_ext("SOW v1.2") == ""
    assert sync.plausible_ext("SOW.PDF") == ".pdf" and sync.plausible_ext("drawing.dwg") == ".dwg"
    assert sync.blob_requeue_reason("Amendment No. 1", "unsupported_ext:. 1", 0, 0, 0, None, None, 0) == "status:unsupported_ext:. 1"


def test_zip_and_portfolio_members_are_never_dropped_silently(monkeypatch, tmp_path: Path) -> None:
    # December 2026: encrypted, oversized, empty and skipped-type members were dropped with no skipped entry,
    # so a zip holding only drawings vanished from the bundle.
    sync = _load(monkeypatch, tmp_path)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("Drawings/sheet1.dwg", b"x")
        zf.writestr("empty.txt", b"")
        zf.writestr("big.pdf", b"%PDF" + b"0" * 4000)
        zf.writestr("sow.txt", b"Statement of work")
        inner = io.BytesIO()
        with zipfile.ZipFile(inner, "w") as izf:
            izf.writestr("photo.jpg", b"jpg")
        zf.writestr("nested.zip", inner.getvalue())
    monkeypatch.setattr(sync, "MAX_FILE_BYTES", 1000)
    skipped: list = []
    members = sync.unpack_recursive(buf.getvalue(), "Package.zip", skipped=skipped)
    assert members == [("Package.zip/sow.txt", b"Statement of work")]
    assert sorted((s["filename"], s["status"]) for s in skipped) == [
        ("Package.zip/big.pdf", "skipped_oversized"),
        ("Package.zip/empty.txt", "member_empty"),
        ("Package.zip/nested.zip/photo.jpg", "skipped_ext:.jpg"),
        ("Package.zip/sheet1.dwg", "skipped_ext:.dwg"),
    ]
    skipped = []
    assert sync.unpack_recursive(b"PK\x03\x04 not really", "Broken.zip", skipped=skipped) == []
    assert skipped == [{"filename": "Broken.zip", "status": "zip_error:BadZipFile"}]

    class Portfolio:
        def pdf_catalog(self):
            return 1

        def xref_get_key(self, _x, _k):
            return ("dict", "<<>>")

        def embfile_count(self):
            return 3

        def embfile_info(self, i):
            return {"filename": ["plan.dwg", "blank.pdf", "rfq.txt"][i]}

        def embfile_get(self, i):
            return [b"x", b"", b"RFQ text"][i]

        def close(self):
            pass

    monkeypatch.setattr(sync.pymupdf, "open", lambda **_k: Portfolio(), raising=False)
    skipped = []
    assert sync.unpack_recursive(b"%PDF portfolio", "RFQ.pdf", skipped=skipped) == [("RFQ.pdf/rfq.txt", b"RFQ text")]
    assert sorted((s["filename"], s["status"]) for s in skipped) == [
        ("RFQ.pdf/blank.pdf", "member_empty"), ("RFQ.pdf/plan.dwg", "skipped_ext:.dwg")]


# --- OCR labels ----------------------------------------------------------------------------------------------

class _Page:
    def __init__(self, text: str) -> None:
        self._text = text

    def get_text(self, _kind: str) -> str:
        return self._text

    def get_pixmap(self, dpi: int = 200):
        return types.SimpleNamespace(tobytes=lambda _fmt: f"png{id(self)}".encode())


class _Doc(list):
    def close(self) -> None:
        pass


class _Q:
    def __init__(self) -> None:
        self.items: list = []

    def put(self, item) -> None:
        self.items.append(item)


def test_ocr_budget_note_counts_finished_pages(monkeypatch, tmp_path: Path) -> None:
    # December 2026 (69f71547): "OCR time budget reached after 34 of 34 scanned pages" when 11 never finished.
    sync = _load(monkeypatch, tmp_path)
    pages = [_Page("") for _ in range(4)]
    monkeypatch.setattr(sync.pymupdf, "open", lambda **_k: _Doc(pages), raising=False)
    monkeypatch.setattr(sync, "OCR_AVAILABLE", True)
    monkeypatch.setattr(sync, "OCR_WORKERS", 1)
    answers = {pages[0]: "SHEET 1 GENERAL NOTES", pages[1]: None, pages[2]: "SHEET 3 DETAILS", pages[3]: None}
    by_png = {f"png{id(p)}".encode(): a for p, a in answers.items()}
    monkeypatch.setattr(sync, "ocr_png_bytes", lambda png, _t=20: by_png[png])
    calls = iter(range(10_000))
    # Time stands still while pages are sent to OCR, then the budget is gone.
    monkeypatch.setattr(sync.time, "monotonic", lambda: 0.0 if next(calls) < 9 else 1e6)
    q = _Q()
    sync._extract_pdf(b"%PDF", q)
    _kind, (text, _n, _s, status) = q.items[-1]
    assert status == "ok_ocr_partial"
    assert "OCR time budget reached: OCR finished 2 of 4 scanned pages; pages 2, 4 not read" in text
    assert "after 4 of 4" not in text


DRAWING_OCR = ("| ae NR 18 2 Slo [Bly _\u2014 0 : yt | \u2014 | | | i & \u00a9 ale e " * 3).strip()
PROSE = "The contractor shall provide all labor, materials and equipment to maintain the grounds of the facility. " * 3


def test_ocr_of_drawings_is_labeled_as_noise(monkeypatch, tmp_path: Path) -> None:
    # December 2026 (69f71547): OCR of engineering drawings was mostly noise but marked "ok_ocr".
    sync = _load(monkeypatch, tmp_path)
    assert sync.ocr_text_is_noise(DRAWING_OCR) is True
    assert sync.ocr_text_is_noise(PROSE) is False
    assert sync.ocr_text_is_noise("too short to judge") is None
    prices = " ".join(f"{i:04d} Janitorial services 12 EA $1,{i:03d}.00" for i in range(1, 8))
    assert sync.ocr_text_is_noise(prices) is False
    monkeypatch.setattr(sync.pymupdf, "open", lambda **_k: _Doc([_Page(""), _Page("")]), raising=False)
    monkeypatch.setattr(sync, "OCR_AVAILABLE", True)
    monkeypatch.setattr(sync, "ocr_png_bytes", lambda _png, _t=20: DRAWING_OCR)
    q = _Q()
    sync._extract_pdf(b"%PDF", q)
    _kind, (text, _n, _s, status) = q.items[-1]
    assert status == "ok_ocr_noisy" and "OCR text on pages 1, 2 looks like drawing or image noise" in text
    monkeypatch.setattr(sync, "ocr_png_bytes", lambda _png, _t=20: PROSE)
    q = _Q()
    sync._extract_pdf(b"%PDF", q)
    assert q.items[-1][1][3] == "ok_ocr"


# --- Which cached files are read again -----------------------------------------------------------------------

def test_requeue_rules(monkeypatch, tmp_path: Path) -> None:
    sync = _load(monkeypatch, tmp_path)
    r = sync.blob_requeue_reason
    two = "--- Page 1 ---\nSOLICITATION\n\n--- Page 2 ---\nSECTION B"
    # Older extractor (no version stored): everything that was not fully read comes back once. A PDF waits for its turn
    # (test_sam_attachments_reread.py), whatever the gap.
    for reader, gaps in ((sync.PDF_READER, [sync.PDF_REREAD] * 4), (2, ["empty", "pages_never_read", "unreadable", "ocr_pages_missing"])):
        monkeypatch.setattr(sync, "PDF_READER", reader)
        assert [r("a.pdf", "ok", 0, 3, 0, "", None, 0), r("a.pdf", "ok", 50, 110, 0, two, None, 0),
                r("a.pdf", "ok", 50, 1, 0, "--- Page 1 ---\n" + "\x01\x02\x03\x04" * 20, None, 0),
                r("a.pdf", "ok_ocr", 50, 20, 20, two, None, 0)] == gaps
    for st in ("needs_ocr", "no_text_extracted", "partly_unreadable", "ok_ocr_partial", "legacy_office_skipped:.doc",
               "docx_error:BadZipFile", "xlsx_error:BadZipFile", "unsupported_ext:.xlsm", "unsupported_ext:.pptx"):
        assert r("f.x", st, 0, 0, 0, None, None, 0) == f"status:{st}"
    # Clean files and types the extractor still does not read stay as they are.
    assert r("a.pdf", "ok", 5000, 2, 0, two, None, 0) is None
    assert r("schema.xsd", "unsupported_ext:.xsd", 0, 0, 0, None, None, 0) is None
    assert r("a.txt", "ok", 10, 0, 0, None, None, 0) is None
    # The current extractor's files: only OCR that may succeed later, a few times; never a loop.
    v = sync.EXTRACTOR_VERSION
    assert r("a.pdf", "needs_ocr", 0, 3, 3, "", v, 1) == "retry:needs_ocr"
    assert r("a.pdf", "needs_ocr", 0, 3, 3, "", v, sync.MAX_BLOB_ATTEMPTS) is None
    assert r("a.pptx", "pptx_error:ValueError", 0, 0, 0, None, v, 1) is None
    assert r("a.pdf", "ok", 0, 3, 0, "", v, 1) is None
    assert r("a.pdf", "parse_timeout_partial", 0, 3, 0, "", v, 1) == "transient"


# --- The queue: fake SAM.gov and R2 --------------------------------------------------------------------------

class Resp:
    def __init__(self, status: int, headers: dict | None = None, content: bytes = b"", data=None) -> None:
        self.status_code, self.headers, self.content, self._data = status, headers or {}, content, data

    def json(self):
        return self._data

    def raise_for_status(self) -> None:
        pass


class FakeSam:
    """SAM.gov's public notice, resources and download pages; counts what is downloaded."""

    def __init__(self, sync, files: dict[str, tuple[str, bytes]], notices: dict[str, dict]) -> None:
        self.sync, self.files, self.notices = sync, files, notices  # rid -> (name, bytes); nid -> {"archived", "rids"}
        self.downloads: list[str] = []
        self.requests: list[str] = []

    def __call__(self, *a, **k):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *a) -> None:
        return None

    def _rid(self, url: str) -> str:
        return url.split("/files/")[1].split("/")[0]

    def head(self, url: str, **_k):
        self.requests.append(url)
        name, _data = self.files[self._rid(url)]
        return Resp(200, {"content-disposition": f'attachment; filename="{name}"'})

    def get(self, url: str, **_k):
        self.requests.append(url)
        base = self.sync.SAM_PUBLIC_OPPS
        if "/files/" in url:
            rid = self._rid(url)
            self.downloads.append(self.files[rid][0])
            return Resp(200, {}, self.files[rid][1])
        if url.endswith("/resources"):
            nid = url[len(f"{base}/v3/opportunities/"):-len("/resources")]
            atts = [{"resourceId": rid, "name": self.files[rid][0], "type": "file", "accessLevel": "public", "deletedFlag": "0"}
                    for rid in self.notices[nid]["rids"]]
            return Resp(200, data={"_embedded": {"opportunityAttachmentList": [{"attachments": atts}]}})
        nid = url[len(f"{base}/v2/opportunities/"):]
        if nid not in self.notices:
            return Resp(404)
        return Resp(200, data={"archived": self.notices[nid].get("archived", False), "deleted": False,
                               "postedDate": "2026-11-20T10:00:00Z", "data2": {"solicitationNumber": "S1", "type": "o"}})


def _rid(n: int) -> str:
    return f"{n:032x}"


def _setup_run(sync, monkeypatch, sam: FakeSam, search: list[dict] | None = None, r2: dict | None = None):
    for k, v in {"SAM_API_KEY": "k", "CLOUDFLARE_API_TOKEN": "t", "CLOUDFLARE_ACCOUNT_ID": "a"}.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setattr(sync, "MIN_REQUEST_INTERVAL", 0.0)
    monkeypatch.setattr(sync, "QUEUE_REQUEST_INTERVAL", 0.0)
    monkeypatch.setattr(sync, "INDEX_REQUEST_INTERVAL", 0.0)
    monkeypatch.setattr(sync, "fetch_window_notices", lambda *a, **k: iter(list(search or [])))
    monkeypatch.setattr(sync, "extract_text_from_bytes", lambda data, name: sync._extract_text_inner(data, name))
    monkeypatch.setattr(sync.httpx, "Client", sam, raising=False)
    store = r2 if r2 is not None else {}
    monkeypatch.setattr(sync, "upload_to_r2", lambda _c, _a, _b, _t, key, payload, **_k: store.__setitem__(key, payload) or True)
    monkeypatch.setattr(sync, "r2_get_object", lambda _ctx, key: store.get(key))
    monkeypatch.setattr(sync, "r2_list_keys", lambda _ctx, prefix: [k for k in store if k.startswith(prefix)])
    monkeypatch.setattr(sync, "delete_from_r2", lambda _c, _a, _b, _t, key: store.pop(key, None) is not None or True)
    return store


def _bundle(store: dict, nid: str) -> dict:
    return json.loads(gzip.decompress(store[f"notices/{nid}.json.gz"]))


def test_time_capped_notice_resumes_and_is_retried_after_7_days(monkeypatch, tmp_path: Path) -> None:
    # December 2026 (69f71547): 205 links, stopped near link 148 every run, restarting at link 0; after 7 days
    # it was never retried. Now each run starts at the first unread link and the queue keeps it going.
    sync = _load(monkeypatch, tmp_path)
    monkeypatch.setattr(sync, "MAX_NOTICE_SECONDS", -1)  # every run reads one new link, then stops
    files = {_rid(i): (f"Part {i}.txt", f"Section {i} text".encode()) for i in range(3)}
    sam = FakeSam(sync, files, {"n" * 32: {"rids": [_rid(i) for i in range(3)]}})
    links = [f"https://sam.gov/api/prod/opps/v3/opportunities/resources/files/{_rid(i)}/download?api_key=null&token=" for i in range(3)]
    today = dt.date.today().isoformat()
    opp = {"noticeId": "n" * 32, "resourceLinks": links, "postedDate": today, "type": "Solicitation"}
    store = _setup_run(sync, monkeypatch, sam, search=[opp])
    sync.run_sync(7)
    assert sam.downloads == ["Part 0.txt"]
    first_run_requests = len(sam.requests)
    b = _bundle(store, "n" * 32)
    assert [f["filename"] for f in b["files"]] == ["Part 0.txt"]
    assert {"status": "notice_time_capped", "remaining_links": 2} in b["skipped"]
    # Next run, the notice is older than the 7-day search: the queue reads link 1 only (link 0 from the cache).
    _setup_run(sync, monkeypatch, sam, search=[], r2=store)
    sync.run_sync(7)
    assert sam.downloads == ["Part 0.txt", "Part 1.txt"]
    assert not any("api_key" in u for u in sam.requests[first_run_requests:])  # the queue never uses the API key
    _setup_run(sync, monkeypatch, sam, search=[], r2=store)
    sync.run_sync(7)
    assert sam.downloads == ["Part 0.txt", "Part 1.txt", "Part 2.txt"]
    b = _bundle(store, "n" * 32)
    assert [f["filename"] for f in b["files"]] == ["Part 0.txt", "Part 1.txt", "Part 2.txt"] and b["skipped"] == []
    db = sqlite3.connect(tmp_path / "state.sqlite")
    assert db.execute("SELECT complete FROM notices").fetchall() == [(1,)]
    assert db.execute("SELECT COUNT(*) FROM requeue WHERE state='pending'").fetchone()[0] == 0


def _seed_legacy(sync, tmp_path: Path, store: dict, nid: str, posted: str, files: list[tuple[str, str, bytes | None, str]]):
    """A notice extracted before the queue: notices row, blobs with no extractor version, and its R2 bundle.
    files: (filename, status, raw bytes or None, cached text)."""
    conn = sync.init_db()
    entries = []
    for name, status, raw, text in files:
        sha = __import__("hashlib").sha256(raw or name.encode()).hexdigest()
        conn.execute("INSERT INTO blobs (sha256, filename, ext, raw_bytes, text_chars, pdf_pages, scanned_pages, status, text_gz) "
                     "VALUES (?,?,?,?,?,?,?,?,?)", (sha, name, Path(name).suffix.lower(), 10, len(text), 0, 0, status,
                                                    gzip.compress(text.encode()) if text else b""))
        entries.append({"filename": name, "sha256": sha, "status": status, "chars": len(text), "text": text})
    conn.execute("INSERT INTO notices (notice_id, posted_date, links_hash, link_count, files_extracted, gz_bytes, r2_key) "
                 "VALUES (?,?,?,?,?,?,?)", (nid, posted, "h", len(files), len(files), 1, f"notices/{nid}.json.gz"))
    conn.commit()
    store[f"notices/{nid}.json.gz"] = gzip.compress(json.dumps(
        {"notice_id": nid, "posted_date": posted, "files": entries, "skipped": []}).encode())
    return conn


def test_stale_files_from_before_the_queue_are_re_extracted(monkeypatch, tmp_path: Path) -> None:
    # The approved one-time re-extract: bundles cached before the queue are indexed from R2, notices holding a
    # stale file are queued, and only the stale files are downloaded again (the rest come from the cache).
    pytest.importorskip("olefile")
    sync = _load(monkeypatch, tmp_path)
    store: dict = {}
    posted = (dt.date.today() - dt.timedelta(days=40)).isoformat()
    good = b"Performance work statement"
    _seed_legacy(sync, tmp_path, store, "a" * 32, posted, [
        ("PWS.txt", "ok", good, "Performance work statement"),
        ("SOW.doc", "legacy_office_skipped:.doc", SOW_DOC, ""),
    ])
    _seed_legacy(sync, tmp_path, store, "b" * 32, posted, [("Clean.txt", "ok", b"clean", "clean")])
    files = {_rid(1): ("PWS.txt", good), _rid(2): ("SOW.doc", SOW_DOC), _rid(3): ("Clean.txt", b"clean")}
    sam = FakeSam(sync, files, {"a" * 32: {"rids": [_rid(1), _rid(2)]}, "b" * 32: {"rids": [_rid(3)]}})
    _setup_run(sync, monkeypatch, sam, r2=store)
    payload_seen = {}
    real_status = sync.write_sync_status
    monkeypatch.setattr(sync, "write_sync_status", lambda *a, **k: payload_seen.update(real_status(*a, **k)) or payload_seen)
    sync.run_sync(7)
    assert sam.downloads == ["SOW.doc"]  # PWS.txt reused; notice b never queued (nothing stale)
    b = _bundle(store, "a" * 32)
    by_name = {f["filename"]: f for f in b["files"]}
    assert by_name["SOW.doc"]["status"] == "ok" and "janitorial services" in by_name["SOW.doc"]["text"]
    assert by_name["SOW.doc"]["extractor_version"] == 3
    assert by_name["PWS.txt"]["text"] == "Performance work statement"
    db = sqlite3.connect(tmp_path / "state.sqlite")
    assert db.execute("SELECT status, extractor_version FROM blobs WHERE filename='SOW.doc'").fetchone() == ("ok", 3)
    assert db.execute("SELECT COUNT(*) FROM notices WHERE indexed=0").fetchone()[0] == 0
    assert payload_seen["queue_pending"] == 0 and payload_seen["last_run_queue_completed"] == 1
    assert payload_seen["last_run_reextracted"] == 1 and payload_seen["bundles_unindexed"] == 0
    # Nothing is downloaded again on the next run (no loop).
    _setup_run(sync, monkeypatch, sam, r2=store)
    sync.run_sync(7)
    assert sam.downloads == ["SOW.doc"]


def test_queue_drops_archived_notices_and_budget_limits_each_run(monkeypatch, tmp_path: Path) -> None:
    sync = _load(monkeypatch, tmp_path)
    store: dict = {}
    posted = (dt.date.today() - dt.timedelta(days=30)).isoformat()
    for i, nid in enumerate(("c" * 32, "d" * 32)):
        _seed_legacy(sync, tmp_path, store, nid, posted, [(f"Old{i}.pptx", "pptx_error:ValueError", f"%PPT{i}".encode(), "")])
    sam = FakeSam(sync, {}, {"c" * 32: {"rids": [], "archived": True}})  # d is gone from SAM.gov (404)
    _setup_run(sync, monkeypatch, sam, r2=store)
    sync.run_sync(7)
    db = sqlite3.connect(tmp_path / "state.sqlite")
    assert sorted(db.execute("SELECT notice_id, state, reason FROM requeue")) == [
        ("c" * 32, "dropped", "inactive"), ("d" * 32, "dropped", "inactive")]
    # A zero budget tries nothing and the status says the queue is stuck.
    sync2 = _load(monkeypatch, tmp_path / "two")
    (tmp_path / "two").mkdir()
    store2: dict = {}
    _seed_legacy(sync2, tmp_path / "two", store2, "e" * 32, posted, [("Scan.pdf", "needs_ocr", b"%PDFx", "")])
    _setup_run(sync2, monkeypatch, FakeSam(sync2, {}, {}), r2=store2)
    monkeypatch.setattr(sync2, "QUEUE_BUDGET_SECONDS", -1)
    seen = {}
    real = sync2.write_sync_status
    monkeypatch.setattr(sync2, "write_sync_status", lambda *a, **k: seen.update(real(*a, **k)) or seen)
    sync2.run_sync(7)
    assert seen["queue_pending"] == 1 and "retry queue has 1 notices due but tried none" in seen["last_error"]


def test_orphan_bundles_of_incomplete_notices_are_pruned_or_retried(monkeypatch, tmp_path: Path) -> None:
    # December 2026: bundles of notices with temporary errors had no notices row, so they were never pruned.
    sync = _load(monkeypatch, tmp_path)
    sam = FakeSam(sync, {_rid(9): ("Late.txt", b"late text")}, {"f" * 32: {"rids": [_rid(9)]}})
    old = (dt.date.today() - dt.timedelta(days=120)).isoformat()
    recent = (dt.date.today() - dt.timedelta(days=20)).isoformat()
    store = {
        f"notices/{'0' * 32}.json.gz": gzip.compress(json.dumps({"notice_id": "0" * 32, "posted_date": old, "files": [], "skipped": [
            {"url_idx": 0, "status": "transient_dl_http_503"}]}).encode()),
        f"notices/{'f' * 32}.json.gz": gzip.compress(json.dumps({"notice_id": "f" * 32, "posted_date": recent, "files": [], "skipped": [
            {"url_idx": 0, "status": "transient_dl_http_503"}]}).encode()),
    }
    _setup_run(sync, monkeypatch, sam, r2=store)
    sync.run_sync(7)
    assert f"notices/{'0' * 32}.json.gz" not in store
    assert [f["filename"] for f in _bundle(store, "f" * 32)["files"]] == ["Late.txt"]
    db = sqlite3.connect(tmp_path / "state.sqlite")
    assert db.execute("SELECT notice_id, complete FROM notices").fetchall() == [("f" * 32, 1)]
    # A row kept for an incomplete notice is pruned at 90 days like any other.
    db.execute("UPDATE notices SET posted_date=?, complete=0", (old,))
    db.commit()
    deleted = []
    monkeypatch.setattr(sync, "delete_from_r2", lambda _c, _a, _b, _t, key: deleted.append(key) or True)
    assert sync.prune_old_attachments(None, "a", "b", "t", sync.init_db()) == 1 and deleted == [f"notices/{'f' * 32}.json.gz"]


def test_old_drawing_ocr_is_relabeled_without_downloading(monkeypatch, tmp_path: Path) -> None:
    sync = _load(monkeypatch, tmp_path)
    store: dict = {}
    posted = (dt.date.today() - dt.timedelta(days=10)).isoformat()
    text = f"--- Page 1 ---\n{DRAWING_OCR}\n\n--- Page 2 ---\n{DRAWING_OCR}"
    conn = _seed_legacy(sync, tmp_path, store, "9" * 32, posted, [("Drawings.pdf", "ok_ocr", b"%PDF draw", text)])
    conn.execute("UPDATE blobs SET pdf_pages=2, scanned_pages=2")
    conn.commit()
    sam = FakeSam(sync, {_rid(5): ("Drawings.pdf", b"%PDF draw")}, {"9" * 32: {"rids": [_rid(5)]}})
    _setup_run(sync, monkeypatch, sam, r2=store)
    sync.run_sync(7)
    assert sam.downloads == []
    f = _bundle(store, "9" * 32)["files"][0]
    assert f["status"] == "ok_ocr_noisy" and "looks like drawing or image noise" in f["text"]


# --- Status and run health -----------------------------------------------------------------------------------

def test_search_that_ends_early_fails_the_run(monkeypatch, tmp_path: Path) -> None:
    # December 2026: a search page that came back empty or short ended the run early, still "ok".
    sync = _load(monkeypatch, tmp_path)
    pages = [Resp(200, {}, data={"totalRecords": 1200, "opportunitiesData": [{"noticeId": str(i)} for i in range(500)]}),
             Resp(200, {}, data={"totalRecords": 1200, "opportunitiesData": [{"noticeId": str(i)} for i in range(200)]})]

    class Client:
        def get(self, *_a, **_k):
            return pages.pop(0)

    stats = sync.Counter()
    got = list(sync.fetch_window_notices(Client(), "k", dt.date(2026, 12, 14), dt.date(2026, 12, 21), stats))
    assert len(got) == 700 and stats["search_shortfall"] == 500
    now = dt.datetime.now(dt.timezone.utc)
    problems = sync.health_problems(stats, now.date().isoformat(), now)
    assert problems == ["SAM search ended early: 500 notices of the window were never returned"]


def test_no_code_after_break_continue_or_return(monkeypatch, tmp_path: Path) -> None:
    # December 2026: the [PROGRESS] log sat after a break, so it never ran.
    tree = ast.parse(SYNC.read_text())
    dead = []
    for node in ast.walk(tree):
        for field in ("body", "orelse", "finalbody"):
            block = getattr(node, field, None)
            if not isinstance(block, list):
                continue
            for i, stmt in enumerate(block[:-1]):
                if isinstance(stmt, (ast.Break, ast.Continue, ast.Return, ast.Raise)):
                    dead.append(block[i + 1].lineno)
    assert dead == []


def test_new_text_is_saved_for_serving_first_and_survives_an_r2_failure(monkeypatch, tmp_path: Path) -> None:
    sync = _load(monkeypatch, tmp_path)
    serving = tmp_path / "sam-attachments.sqlite"
    monkeypatch.setattr(sync, "SERVING_DB", serving)
    con = sqlite3.connect(serving)
    con.execute("CREATE TABLE objects (key TEXT PRIMARY KEY, updated_at TEXT NOT NULL, body BLOB)")
    con.commit()
    sam = FakeSam(sync, {_rid(0): ("PWS.txt", b"Performance work statement")}, {"n" * 32: {"rids": [_rid(0)]}})
    link = f"https://sam.gov/api/prod/opps/v3/opportunities/resources/files/{_rid(0)}/download?api_key=null&token="
    opp = {"noticeId": "n" * 32, "resourceLinks": [link], "postedDate": dt.date.today().isoformat(), "type": "Solicitation"}
    _setup_run(sync, monkeypatch, sam, search=[opp])
    monkeypatch.setattr(sync, "upload_to_r2", lambda *_a, **_k: False)
    sync.run_sync(7)
    key = "notices/" + "n" * 32 + ".json.gz"
    rows = {k: (u, b) for k, u, b in con.execute("SELECT * FROM objects")}
    assert rows[key][0] == sync.WAITING_FOR_R2
    assert json.loads(gzip.decompress(rows[key][1]))["files"][0]["filename"] == "PWS.txt"
    assert json.loads(rows["_status.json"][1])["changed_at"]  # retires answers cached without the new text
    # R2 is back: the retry uploads it, and both sides name the same version.
    store = _setup_run(sync, monkeypatch, sam, search=[opp])
    sync.run_sync(7)
    rows = {k: (u, b) for k, u, b in con.execute("SELECT * FROM objects")}
    updated = sqlite3.connect(tmp_path / "state.sqlite").execute("SELECT updated_at FROM notices").fetchone()[0]
    assert rows[key] == (updated, store[key]) and rows["_status.json"][1] == store["_status.json"]


# --- Job safety: quiet hours, throttling, order, undo copies, original files ------------------------------------

def _queue(sync, monkeypatch, notices: dict[str, tuple[str, str]], search: list[dict] | None = None):
    """Queued notices, each {nid: (reason, posted date)} with one text file on SAM.gov, in the order given."""
    files = {_rid(i): (f"File {nid[0]}.txt", f"Text of {nid[0]}".encode()) for i, nid in enumerate(notices)}
    sam = FakeSam(sync, files, {nid: {"rids": [_rid(i)]} for i, nid in enumerate(notices)})
    store = _setup_run(sync, monkeypatch, sam, search=search)
    conn = sync.init_db()
    for nid, (reason, posted) in notices.items():
        sync.enqueue(conn, nid, reason, posted)
    conn.commit()
    return sam, store, conn


def _days_ago(n: int) -> str:
    return (dt.date.today() - dt.timedelta(days=n)).isoformat()


def _throttle(sam: FakeSam, monkeypatch, nid: str | None = None) -> None:
    real = sam.get
    monkeypatch.setattr(sam, "get", lambda url, **k: Resp(429) if "/v2/opportunities/" in url and (nid is None or nid in url) else real(url, **k))


def test_quiet_hours(monkeypatch, tmp_path: Path) -> None:
    sync = _load(monkeypatch, tmp_path)
    at = lambda clock: sync.queue_is_quiet(dt.datetime.fromisoformat(f"2026-12-30T{clock}+00:00"))  # noqa: E731
    assert not at("10:30:00")  # no window unless the unit names one
    unit = (ROOT / "deploy/origin/sam-attachments-sync.service").read_text()
    assert "\nEnvironment=SAM_ATTACHMENTS_QUEUE_QUIET_UTC=10:15-11:30\n" in unit
    monkeypatch.setattr(sync, "QUEUE_QUIET_UTC", "10:15-11:30")
    assert [at(t) for t in ("10:14:59", "10:15:00", "11:29:59", "11:30:00", "00:00:00")] == [False, True, True, False, False]


def test_the_queue_starts_nothing_in_quiet_hours_and_that_is_no_alarm(monkeypatch, tmp_path: Path) -> None:
    sync = _load(monkeypatch, tmp_path)
    today = dt.date.today().isoformat()
    opp = {"noticeId": "n" * 32, "resourceLinks": [sync.public_download_url(_rid(0))], "postedDate": today}
    sam, store, _conn = _queue(sync, monkeypatch, {"a" * 32: ("transient", today)}, search=[opp])
    monkeypatch.setattr(sync, "queue_is_quiet", lambda: True)
    status = sync.run_sync(7)
    assert status["ok"] and status["last_run_queue_tried"] == 0 and status["queue_pending"] == 1
    assert list(k for k in store if k.startswith("notices/")) == [f"notices/{'n' * 32}.json.gz"]  # new notices go on
    # The alarm itself is as it was.
    now = dt.datetime.now(dt.timezone.utc)
    assert sync.health_problems({"queue_due": 1}, today, now) == ["retry queue has 1 notices due but tried none"]
    assert sync.health_problems({"queue_due": 1, "queue_quiet": 1}, today, now) == []
    monkeypatch.setattr(sync, "queue_is_quiet", lambda: False)
    _setup_run(sync, monkeypatch, sam, r2=store)
    assert sync.run_sync(7)["queue_pending"] == 0


def test_the_quiet_hours_stop_a_queue_that_is_going(monkeypatch, tmp_path: Path) -> None:
    sync = _load(monkeypatch, tmp_path)
    _sam, store, _conn = _queue(sync, monkeypatch, {c * 32: ("transient", _days_ago(1)) for c in "abc"})
    asked = iter([False, True])
    monkeypatch.setattr(sync, "queue_is_quiet", lambda: next(asked))
    status = sync.run_sync(7)
    assert status["ok"] and status["last_run_queue_completed"] == 1 and status["queue_pending"] == 2


def test_unfinished_notices_come_first_then_rereads_newest_first(monkeypatch, tmp_path: Path) -> None:
    sync = _load(monkeypatch, tmp_path)
    sam, _store, _conn = _queue(sync, monkeypatch, {
        "a" * 32: ("file:reader3", _days_ago(40)), "b" * 32: ("rebundle", _days_ago(2)), "c" * 32: ("time_capped", _days_ago(50)),
        "d" * 32: ("file:reader3", _days_ago(10)), "e" * 32: ("transient", _days_ago(1))})
    sync.run_sync(7)
    assert sam.downloads == [f"File {c}.txt" for c in "cebda"]


def test_a_throttled_reread_pauses_rereads_for_three_runs_only(monkeypatch, tmp_path: Path) -> None:
    sync = _load(monkeypatch, tmp_path)
    old, new = "a" * 32, "b" * 32
    sam, store, conn = _queue(sync, monkeypatch, {old: ("file:reader3", _days_ago(9)), new: ("file:reader3", _days_ago(3)), "c" * 32: ("file:reader3", _days_ago(5))})
    # A day with something posted, so that the lag is no problem of its own.
    conn.execute("INSERT INTO notices (notice_id, posted_date, indexed) VALUES ('x', ?, 1)", (dt.date.today().isoformat(),))
    conn.commit()
    with monkeypatch.context() as m:
        _throttle(sam, m)
        status = sync.run_sync(7)
    assert status["ok"] and status["last_error"] is None and status["last_run_429s"] == 3
    until = dt.datetime.fromisoformat(status["reread"]["paused_until"])
    hours = (until - dt.datetime.now(dt.timezone.utc)).total_seconds() / 3600
    assert 12 < hours < 16  # past the third 4-hourly run from now, before the fourth
    # The next run reads what is new and what is unfinished, and no re-read; no alarm for the ones that wait.
    sync.enqueue(conn, "d" * 32, "transient", _days_ago(1))
    conn.commit()
    sam.notices["d" * 32] = {"rids": [_rid(7)]}
    sam.files[_rid(7)], sam.files[_rid(8)] = ("File d.txt", b"Text of d"), ("New.txt", b"New text")
    opp = {"noticeId": "n" * 32, "resourceLinks": [sync.public_download_url(_rid(8))], "postedDate": dt.date.today().isoformat()}
    _setup_run(sync, monkeypatch, sam, search=[opp], r2=store)
    status = sync.run_sync(7)
    assert sam.downloads == ["New.txt", "File d.txt"] and status["ok"] and status["queue_pending"] == 3
    status = sync.run_sync(7)
    assert status["ok"] and status["last_run_queue_tried"] == 0
    # Once the time is over they go on.
    conn.execute("UPDATE meta SET value=? WHERE key='reread_paused_until'", ("2026-01-01T00:00:00+00:00",))
    conn.execute("UPDATE requeue SET next_try_at=NULL")
    conn.commit()
    status = sync.run_sync(7)
    assert status["queue_pending"] == 0 and status["reread"]["paused_until"] is None


def test_a_throttle_on_an_unfinished_notice_still_fails_the_run(monkeypatch, tmp_path: Path) -> None:
    sync = _load(monkeypatch, tmp_path)
    sam, _store, _conn = _queue(sync, monkeypatch, {c * 32: ("transient", _days_ago(1)) for c in "abc"} | {"d" * 32: ("file:reader3", _days_ago(1))})
    _throttle(sam, monkeypatch)
    status = sync.run_sync(7)
    assert not status["ok"] and "circuit_breaker_tripped" in status["last_error"] and status["reread"]["paused_until"] is None
    assert status["last_run_queue_tried"] == 3


def _cached(conn, sha: str) -> tuple:
    status, text, version = conn.execute("SELECT status, text_gz, extractor_version FROM blobs WHERE sha256=?", (sha,)).fetchone()
    return status, gzip.decompress(text).decode() if text else "", version


def test_replaced_text_is_saved_first_can_be_put_back_and_is_pruned(monkeypatch, tmp_path: Path) -> None:
    sync = _load(monkeypatch, tmp_path)
    store: dict = {}
    raw = b"The full text"
    conn = _seed_legacy(sync, tmp_path, store, "a" * 32, _days_ago(5), [("Plan.txt", "ok_ocr_partial", raw, "Half the text")])
    sha = __import__("hashlib").sha256(raw).hexdigest()
    sam = FakeSam(sync, {_rid(0): ("Plan.txt", raw)}, {"a" * 32: {"rids": [_rid(0)]}})
    _setup_run(sync, monkeypatch, sam, r2=store)
    before = sync._now_iso()
    sync.run_sync(7)
    assert _cached(conn, sha) == ("ok", "The full text", sync.EXTRACTOR_VERSION)
    saved = conn.execute("SELECT sha256, status, text_gz, extractor_version, filename, raw_bytes FROM blobs_prev").fetchall()
    assert [(r[0], r[1], gzip.decompress(r[2]).decode(), *r[3:]) for r in saved] == [(sha, "ok_ocr_partial", "Half the text", None, "Plan.txt", 10)]
    # Replaced once more: the text from before `since` comes back, not the one in between; twice is the same.
    sync.save_previous(conn, sha)
    conn.execute("UPDATE blobs SET text_gz=? WHERE sha256=?", (gzip.compress(b"Third"), sha))
    for _ in range(2):
        assert sync.restore_previous(conn, before) == [sha]
        assert _cached(conn, sha) == ("ok_ocr_partial", "Half the text", None)
    assert sync.restore_previous(conn, sync._now_iso()) == []
    assert conn.execute("SELECT COUNT(*) FROM blobs_prev").fetchone()[0] == 4
    # Kept 30 days.
    ago = lambda days: (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=days)).isoformat()  # noqa: E731
    conn.execute("UPDATE blobs_prev SET saved_at=? WHERE id=1", (ago(31),))
    conn.execute("UPDATE blobs_prev SET saved_at=? WHERE id=2", (ago(29),))
    sync.prune_previous(conn)
    assert [r[0] for r in conn.execute("SELECT id FROM blobs_prev ORDER BY id")] == [2, 3, 4]


def test_relabeled_drawing_text_is_saved_first(monkeypatch, tmp_path: Path) -> None:
    sync = _load(monkeypatch, tmp_path)
    text = "--- Page 1 ---\n" + "\n".join("| ~ i | = ae \u2014 : r" for _ in range(40))
    conn = _seed_legacy(sync, tmp_path, {}, "a" * 32, _days_ago(5), [("Drawing.pdf", "ok_ocr", b"%PDFd", text)])
    conn.execute("UPDATE blobs SET pdf_pages=1, scanned_pages=1")
    sync.refresh_blob_flags(types.SimpleNamespace(conn=conn, stats=__import__("collections").Counter()))
    assert conn.execute("SELECT status FROM blobs").fetchone()[0] == "ok_ocr_noisy"
    (status, saved), = conn.execute("SELECT status, text_gz FROM blobs_prev").fetchall()
    assert status == "ok_ocr" and gzip.decompress(saved).decode() == text


@pytest.fixture
def originals(monkeypatch, tmp_path: Path):
    """The job's module and a folder that passes for one on the data volume with most of it free."""
    sync = _load(monkeypatch, tmp_path)
    folder = tmp_path / "originals"
    folder.mkdir()
    monkeypatch.setattr(sync, "_root_device", lambda: -1)
    monkeypatch.setattr(sync.shutil, "disk_usage", lambda _p: types.SimpleNamespace(total=1000, used=100, free=900))
    return sync, folder


def test_an_original_is_kept_once_whole_and_private(originals) -> None:
    sync, folder = originals
    keep = sync.Originals(str(folder), 100)
    keep.keep(b"abc", "s1")
    keep.keep(b"abc", "s1")
    assert (folder / "s1").read_bytes() == b"abc" and (folder / "s1").stat().st_mode & 0o777 == 0o600
    assert [p.name for p in folder.iterdir()] == ["s1"]
    assert keep.status() == sync.Originals(str(folder), 100).status() == {"kept": 1, "bytes": 3, "cap_bytes": 100, "keeping": True}


def test_originals_stop_at_the_limit_or_when_space_runs_low_or_cannot_be_written(originals, monkeypatch) -> None:
    sync, folder = originals
    keep = sync.Originals(str(folder), 5)
    for name in ("s1", "s2", "s3"):
        keep.keep(b"abc", name)
    assert keep.status() == {"kept": 1, "bytes": 3, "cap_bytes": 5, "keeping": False}
    monkeypatch.setattr(sync.shutil, "disk_usage", lambda _p: types.SimpleNamespace(total=1000, used=798, free=202))
    keep = sync.Originals(str(folder), 100)
    keep.keep(b"ab", "s2")
    assert keep.keeping and keep.kept == 2
    keep.keep(b"abc", "s3")
    assert not keep.keeping and keep.kept == 2
    monkeypatch.setattr(sync.shutil, "disk_usage", lambda _p: types.SimpleNamespace(total=1000, used=100, free=900))
    keep = sync.Originals(str(folder), 100)
    monkeypatch.setattr(sync.os, "fsync", lambda _fd: (_ for _ in ()).throw(OSError(28, "No space left on device")))
    keep.keep(b"abc", "s3")
    assert not keep.keeping and not (folder / "s3").exists()
    keep.prune({"s1", "s2"})
    assert sorted(p.name for p in folder.iterdir()) == ["s1", "s2"]  # the half-written one is gone


def test_originals_never_go_to_the_system_disk(originals, monkeypatch) -> None:
    sync, folder = originals
    off = {"kept": 0, "bytes": 0, "cap_bytes": 100, "keeping": False}
    monkeypatch.setattr(sync, "_root_device", lambda: folder.stat().st_dev)
    for where in (str(folder), str(folder / "missing"), ""):
        keep = sync.Originals(where, 100)
        keep.keep(b"abc", "s1")
        keep.prune(set())
        assert keep.status() == off
    assert list(folder.iterdir()) == []


def test_originals_go_when_their_text_goes(originals) -> None:
    sync, folder = originals
    keep = sync.Originals(str(folder), 100)
    for name in ("held", "gone", "new"):
        keep.keep(b"abc", name)
    long_ago = sync.time.time() - 8 * 86400
    for name in ("held", "gone"):
        sync.os.utime(folder / name, (long_ago, long_ago))
    keep.prune({"held"})  # "new" may belong to a notice whose upload failed
    assert sorted(p.name for p in folder.iterdir()) == ["held", "new"]
    assert (keep.kept, keep.bytes) == (2, 6)


def test_a_run_keeps_originals_and_prunes_them_with_the_notice(originals, monkeypatch, tmp_path: Path) -> None:
    sync, folder = originals
    monkeypatch.setattr(sync, "ORIGINALS_DIR", str(folder))
    monkeypatch.setattr(sync, "ORIGINALS_CAP_BYTES", 10_000)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("Inner.txt", "Inside")
    files = {_rid(0): ("A.txt", b"Same"), _rid(1): ("B.txt", b"Same"), _rid(2): ("C.zip", buf.getvalue())}
    opp = {"noticeId": "n" * 32, "resourceLinks": [sync.public_download_url(r) for r in files], "postedDate": dt.date.today().isoformat()}
    uploads: dict = {}
    _setup_run(sync, monkeypatch, FakeSam(sync, files, {}), search=[opp], r2=uploads)
    status = sync.run_sync(7)
    assert sorted(p.read_bytes() for p in folder.iterdir()) == [b"Inside", b"Same"]
    assert status["originals"] == {"kept": 2, "bytes": 10, "cap_bytes": 10_000, "keeping": True}
    # What is public says nothing of either.
    public = json.loads(uploads["_status.json"])
    assert public == {k: v for k, v in status.items() if k not in ("reread", "repair", "originals", "retouch", "index")}
    assert json.loads((tmp_path / "status.json").read_text()) == status
    assert status["reread"] == {"kind": None, "distinct_total": 0, "distinct_done": 0, "kept_old": 0, "not_downloadable": 0, "paused_until": None}
    conn = sync.init_db()
    conn.execute("UPDATE notices SET posted_date=?", (_days_ago(91),))
    conn.commit()
    for p in folder.iterdir():
        sync.os.utime(p, (0, 0))
    _setup_run(sync, monkeypatch, FakeSam(sync, {}, {}), r2=uploads)
    assert sync.run_sync(7)["originals"]["kept"] == 0 and list(folder.iterdir()) == []


def test_a_run_that_cannot_keep_originals_is_still_fine(originals, monkeypatch) -> None:
    sync, folder = originals
    monkeypatch.setattr(sync, "ORIGINALS_DIR", str(folder / "missing"))
    opp = {"noticeId": "n" * 32, "resourceLinks": [sync.public_download_url(_rid(0))], "postedDate": dt.date.today().isoformat()}
    store = _setup_run(sync, monkeypatch, FakeSam(sync, {_rid(0): ("A.txt", b"Text")}, {}), search=[opp])
    status = sync.run_sync(7)
    assert status["ok"] and status["originals"]["keeping"] is False and _bundle(store, "n" * 32)["files"][0]["text"] == "Text"


def test_the_units_name_the_folders_the_jobs_open() -> None:
    origin = ROOT / "deploy/origin"
    maker = (origin / "attachment-originals-folders.service").read_text()
    assert "\nConditionPathIsMountPoint=/mnt/fast\n" in maker and " -m 0700 " in maker
    for unit, name, own in (("sam-attachments-sync", "sam-gov", "/var/lib/sam-attachments /var/lib/sam-history/db"),
                            ("grants-gov-attachments-sync", "grants-gov", "/var/lib/grants-gov-copy/attachments /var/lib/grants-gov-copy/db")):
        text = (origin / f"{unit}.service").read_text()
        folder = f"/mnt/fast/attachment-originals/{name}"
        for line in ("OOMPolicy=continue", "AllowedCPUs=12-19", "Nice=10", "ProtectSystem=strict", "ProtectHome=true",
                     f"BindPaths={own}", f"BindPaths=-{folder}", f"Environment=ATTACHMENT_ORIGINALS_DIR={folder}"):
            assert f"\n{line}\n" in text, (unit, line)
        assert re.search(r"^Wants=.* attachment-originals-folders\.service$", text, re.M) and re.search(r"^After=.* attachment-originals-folders\.service", text, re.M)
        assert folder in maker


def test_the_sam_unit_fixes_its_python_and_libraries_and_runs_without_the_network() -> None:
    text = (ROOT / "deploy/origin/sam-attachments-sync.service").read_text()
    for line in ("MemoryHigh=6G", "MemoryMax=8G", "Environment=UV_PYTHON_INSTALL_DIR=/var/cache/sam-attachments/python", "Environment=UV_PYTHON_PREFERENCE=only-managed"):
        assert f"\n{line}\n" in text
    assert "--python 3.12.13 " in text and re.search(r"^Environment=UV_EXCLUDE_NEWER=\d{4}-\d\d-\d\dT", text, re.M)
    assert "\nExecStart=/usr/local/bin/uv run --offline $UV_RUN python3 /opt/mcp-origin/sync/sam-attachments-sync.py --days 7\n" in text
