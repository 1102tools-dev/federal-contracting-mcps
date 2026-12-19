"""Acquisition.gov MCP: page-image OCR for PDFs without a usable text layer (2026-12-19).

Agency deviations with no usable text layer (DOE Type3 fonts without a
character map, ED/FCC/NRC pages drawn as vector outlines, CPSC/SSA scans) read
as empty pages, and print-to-PDF memos whose text layer drops phrases drawn as
shapes (GSA Part 42 Supplement 1) were called "complete". OCR is optional: the
fake-engine tests run everywhere; the real one needs pypdfium2 and tesseract.
"""
from pathlib import Path

import pytest
from pypdf import PdfWriter

from acquisition_gov_mcp import _pdf

FIXTURES = Path(__file__).parent / "fixtures/content-round"


def fixture(name: str) -> bytes:
    return (FIXTURES / f"{name}.pdf").read_bytes()


def blank_pdf(pages: int = 1) -> bytes:
    import io
    writer = PdfWriter()
    for _ in range(pages):
        writer.add_blank_page(width=612, height=792)
    stream = io.BytesIO()
    writer.write(stream)
    return stream.getvalue()


@pytest.fixture
def fake_ocr(monkeypatch):
    """OCR "available", with page text supplied by the test instead of tesseract."""
    reads: dict[int, str] = {}
    calls: list[int] = []

    def read(self, index):
        calls.append(index)
        value = reads.get(index, "")
        if isinstance(value, Exception):
            raise value
        return value

    monkeypatch.setattr(_pdf, "ocr_available", lambda: True)
    monkeypatch.setattr(_pdf._PageOcr, "read", read)
    return reads, calls


SCANNED_TEXT = ("MEMORANDUM\nSubject: Approval to Update Contract Rules for FAR Parts 16 and 52\n"
                "Date: November 30, 2026\nThe contracting officer shall use the model deviation text.")


@pytest.mark.p1
def test_scanned_page_is_read_with_ocr_and_labeled(fake_ocr):
    reads, _ = fake_ocr
    reads[0] = SCANNED_TEXT
    text, status, warnings, fields, total, end = _pdf._read_pdf(blank_pdf(), page_start=1, page_end=None, ocr=True)
    assert status == "partial"
    assert text.startswith(f"[Page 1]\n{_pdf.OCR_NOTICE}\n")
    assert "Approval to Update Contract Rules" in text
    assert warnings == [_pdf.ocr_warning(1)]
    assert "recovered with OCR" in warnings[0]


@pytest.mark.p1
def test_ocr_is_off_unless_requested(fake_ocr):
    reads, calls = fake_ocr
    reads[0] = SCANNED_TEXT
    text, status, warnings, *_ = _pdf._read_pdf(blank_pdf(), page_start=1, page_end=None)
    assert calls == [] and status == "unextractable"
    assert "may be scanned images" in warnings[-1]


@pytest.mark.p1
def test_unreadable_font_encoding_page_is_recovered_with_ocr(fake_ocr):
    """DOE's Type3 fonts have no character map: the text layer is glyph ids."""
    reads, calls = fake_ocr
    for index in range(3):
        reads[index] = f"CLASS DEVIATION page {index + 1}\nFEDERAL ACQUISITION REGULATION (FAR) PART 19"
    without = _pdf._read_pdf(fixture("doe-part19"), page_start=1, page_end=3)
    assert without[1] == "unextractable"
    assert any("unreadable font encoding" in w for w in without[2])
    text, status, warnings, *_ = _pdf._read_pdf(fixture("doe-part19"), page_start=1, page_end=3, ocr=True)
    assert status == "partial" and calls == [0, 1, 2]
    assert text.count(_pdf.OCR_NOTICE) == 3 and "CLASS DEVIATION page 2" in text
    assert warnings == [_pdf.ocr_warning(n) for n in (1, 2, 3)]


@pytest.mark.p1
def test_outlined_page_is_recovered_with_ocr_instead_of_withheld(fake_ocr):
    reads, _ = fake_ocr
    reads[1] = "Makes the use of OFPP-designated contracts mandatory for this category of supplies and services."
    text, status, warnings, *_ = _pdf._read_pdf(fixture("gsa-part8-supplement1"), page_start=2, page_end=2, ocr=True)
    assert status == "partial"
    assert "Important words could not be extracted" not in text
    assert "contracts mandatory" in text and _pdf.OCR_NOTICE in text
    assert _pdf.ocr_warning(2) in warnings
    assert not any("outlined text that could not be recovered" in w for w in warnings)


@pytest.mark.p1
def test_text_layer_missing_phrases_is_replaced_by_labeled_ocr(fake_ocr):
    """GSA Part 42 Supplement 1: whole sentences drawn as shapes, absent from the text layer."""
    reads, _ = fake_ocr
    layer = _pdf._read_pdf(fixture("dos-part1-letterhead"), page_start=1, page_end=1)[0].split("\n", 1)[1]
    reads[0] = layer + "\nThe Bureau of Administration establishes bedrock principles for every acquisition."
    text, status, warnings, *_ = _pdf._read_pdf(fixture("dos-part1-letterhead"), page_start=1, page_end=1, ocr=True)
    assert status == "partial" and warnings == [_pdf.ocr_warning(1)]
    assert "establishes bedrock principles" in text and _pdf.OCR_NOTICE in text


@pytest.mark.p1
def test_complete_text_layer_with_a_drawn_seal_is_kept(fake_ocr):
    """CFTC's seal is drawn with letter-sized curves; OCR finds nothing the text layer lacks."""
    reads, calls = fake_ocr
    layer = _pdf._read_pdf(fixture("cftc-part12-supplement1-page3"), page_start=1, page_end=1)
    reads[0] = layer[0].split("\n", 1)[1] + "\nDigitally signed by WILLIAM ROBERSON\nDate: 2025.08.20 10:11:12 -04'00'"
    text, status, warnings, *_ = _pdf._read_pdf(fixture("cftc-part12-supplement1-page3"), page_start=1, page_end=1, ocr=True)
    assert calls in ([], [0])  # checked only when enough letter-sized curves sit in the body
    assert (text, status, warnings) == (layer[0], "complete", [])
    assert _pdf.OCR_NOTICE not in text


@pytest.mark.p1
def test_ordinary_text_page_never_runs_ocr(fake_ocr):
    _, calls = fake_ocr
    text, status, warnings, *_ = _pdf._read_pdf(fixture("nasa-part39-revisiona"), page_start=1, page_end=2, ocr=True)
    assert calls == [] and status == "complete" and not warnings


@pytest.mark.p2
def test_ocr_failure_or_nothing_recognized_keeps_the_old_result(fake_ocr):
    reads, _ = fake_ocr
    reads[0] = RuntimeError("tesseract exited with status 1")
    reads[1] = "  \n"
    text, status, warnings, *_ = _pdf._read_pdf(blank_pdf(2), page_start=1, page_end=None, ocr=True)
    assert status == "unextractable" and _pdf.OCR_NOTICE not in text
    assert "Page 1 OCR failed: RuntimeError." in warnings


@pytest.mark.p2
def test_sparse_text_layer_is_partial_without_ocr(monkeypatch):
    """Local installs without OCR: a page with many shape-drawn letters is not complete."""
    monkeypatch.setattr(_pdf, "ocr_available", lambda: False)
    text, status, warnings, *_ = _pdf._read_pdf(fixture("dos-part1-letterhead"), page_start=1, page_end=1, ocr=True)
    assert status == "partial" and warnings == [_pdf.sparse_warning(1)]
    assert "Acquisition Alert 25-17" in " ".join(text.split()) and "[Parser notice:" not in text


@pytest.mark.p2
def test_missing_letters_ignore_signature_stamps_and_joined_words():
    layer = "Office ofFinance\nThe contracting officer shall use the model text."
    assert _pdf._ocr_missing_letters(layer, "Office of Finance\nDocusign Envelope ID: 16AF76FC-086F-47BF\n"
                                            "Digitally signed by CHRISTOPHER ROSIER\nThe contracting officer shall use the model text.") == 0
    assert _pdf._ocr_missing_letters(layer, layer + "\nSubpart 42.10 is renumbered from subpart 42.13 and streamlined.") >= 36


@pytest.mark.p3
def test_ocr_can_be_turned_off_and_needs_both_tools(monkeypatch):
    monkeypatch.setenv("ACQUISITION_GOV_PDF_OCR", "0")
    assert _pdf.ocr_available() is False
    monkeypatch.delenv("ACQUISITION_GOV_PDF_OCR")
    monkeypatch.setattr(_pdf.shutil, "which", lambda name: None)
    assert _pdf.ocr_available() is False


@pytest.mark.p1
def test_real_ocr_reads_doe_type3_page(monkeypatch):
    monkeypatch.delenv("ACQUISITION_GOV_PDF_OCR", raising=False)
    if not _pdf.ocr_available():
        pytest.skip("needs pypdfium2 and tesseract")
    text, status, warnings, *_ = _pdf._read_pdf(fixture("doe-part19"), page_start=1, page_end=1, ocr=True)
    assert status == "partial" and warnings[0] == _pdf.ocr_warning(1)
    assert "CLASS DEVIATION" in text and "FEDERAL ACQUISITION REGULATION" in text
