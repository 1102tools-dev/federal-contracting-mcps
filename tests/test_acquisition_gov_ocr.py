"""The hosted Acquisition.gov copy reads pages without a usable text layer with OCR (2026-12-19).

OCR is part of every copy load. On the origin server copy-sync.sh sets
ACQUISITION_GOV_REQUIRE_OCR=1: a host missing tesseract or pypdfium2 must fail
the run (non-zero exit, so the failure alert fires), never skip OCR quietly.
"""
import importlib.util
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("load_acquisition_gov_ocr", ROOT / "scripts/load_acquisition_gov.py")
loader = importlib.util.module_from_spec(spec)
spec.loader.exec_module(loader)
_pdf = loader._pdf
FIXTURES = ROOT / "servers/acquisition-gov-mcp/tests/fixtures/content-round"


def blank_pdf(pages: int = 1) -> bytes:
    import io
    from pypdf import PdfWriter
    writer = PdfWriter()
    for _ in range(pages):
        writer.add_blank_page(width=612, height=792)
    stream = io.BytesIO()
    writer.write(stream)
    return stream.getvalue()


@pytest.fixture
def no_ocr(monkeypatch):
    monkeypatch.setattr(_pdf, "ocr_available", lambda: False)


def test_required_ocr_missing_fails_the_load_before_it_starts(monkeypatch, tmp_path, no_ocr):
    monkeypatch.setenv(loader.REQUIRE_OCR_ENV, "1")
    with pytest.raises(SystemExit) as raised:
        loader.main(["--local", str(tmp_path / "d1.sqlite"), "--replay", str(tmp_path / "rec")])
    assert raised.value.code not in (None, 0)
    assert "page OCR is unavailable" in str(raised.value.code)
    assert not (tmp_path / "d1.sqlite").exists(), "nothing is written by a load that cannot OCR"


def test_required_ocr_missing_fails_every_pdf_parse(monkeypatch, no_ocr):
    """A host that loses tesseract mid-run fails the parse instead of storing empty pages."""
    monkeypatch.setenv(loader.REQUIRE_OCR_ENV, "1")
    with pytest.raises(loader.OcrUnavailable):
        loader.parse_pdf(blank_pdf())
    with pytest.raises(loader.OcrUnavailable):
        loader.parse_guidance_pdf(blank_pdf())
    with pytest.raises(loader.OcrUnavailable):
        loader.read_pdf(blank_pdf(), 1, 1)


def test_ocr_turned_off_by_variable_still_fails_when_required(monkeypatch):
    monkeypatch.setenv(loader.REQUIRE_OCR_ENV, "1")
    monkeypatch.setenv("ACQUISITION_GOV_PDF_OCR", "0")
    with pytest.raises(loader.OcrUnavailable):
        loader.check_ocr()


def test_without_the_requirement_a_load_degrades_to_the_text_layer(monkeypatch, no_ocr):
    monkeypatch.delenv(loader.REQUIRE_OCR_ENV, raising=False)
    loader.check_ocr()
    page = loader.parse_pdf(blank_pdf())["pages"][0]
    assert page["text"] == "" and page["failure"] is None


def test_ocr_pages_are_stored_with_their_notice_and_flag(monkeypatch):
    monkeypatch.setenv(loader.REQUIRE_OCR_ENV, "1")
    monkeypatch.setattr(_pdf, "ocr_available", lambda: True)
    monkeypatch.setattr(_pdf._PageOcr, "read", lambda self, index: f"Scanned memorandum page {index + 1}\nThe contracting officer shall comply.")
    parsed = loader.parse_pdf(blank_pdf(2), source_url="https://www.acquisition.gov/x.pdf")
    for number, page in enumerate(parsed["pages"], 1):
        assert page["failure"] == _pdf.OCR_FAILURE
        assert page["text"].startswith(_pdf.OCR_NOTICE + "\n")
        assert f"Scanned memorandum page {number}" in page["text"]
    guidance = loader.parse_guidance_pdf(blank_pdf(1))
    assert guidance["info"]["status"] == "partial"
    assert guidance["info"]["warnings"] == [_pdf.ocr_warning(1)]


def test_sparse_pages_are_flagged_for_the_worker(no_ocr):
    parsed = loader.parse_pdf((FIXTURES / "dos-part1-letterhead.pdf").read_bytes())
    page = parsed["pages"][0]
    assert page["failure"] == _pdf.SPARSE_FAILURE
    assert "Acquisition Alert 25-17" in " ".join(page["text"].split())


def test_origin_requires_ocr_and_provisions_tesseract():
    copy_sync = (ROOT / "deploy/origin/copy-sync.sh").read_text()
    assert "export ACQUISITION_GOV_REQUIRE_OCR=1" in copy_sync
    packages = (ROOT / "deploy/origin/host-packages.txt").read_text().split()
    assert {"tesseract-ocr", "tesseract-ocr-eng"} <= set(packages)
    update = (ROOT / "deploy/origin/update.sh").read_text()
    assert '"deploy/origin/install-host-packages.sh:install-host-packages.sh"' in update
    assert '"deploy/origin/host-packages.txt:host-packages.txt"' in update
    pyproject = (ROOT / "servers/acquisition-gov-mcp/pyproject.toml").read_text()
    assert 'default-groups = ["dev", "copy"]' in pyproject and '"pypdfium2' in pyproject
