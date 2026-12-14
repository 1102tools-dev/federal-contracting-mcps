"""Bounded PDF text extraction; invoked in an isolated process by HTTP tools."""
from __future__ import annotations
import io
import re
from datetime import datetime
from typing import Any
from pypdf import PdfReader
from pypdf.generic import ContentStream
from ._errors import UserInputError
from .constants import MAX_PDF_PAGES, MAX_PDF_TEXT_CHARACTERS, MAX_PDF_PAGE_STREAM_BYTES

class UnreadableFontEncoding(ValueError):
    """PDF text consists of unresolved font glyph identifiers."""


class PdfPageRangeError(ValueError):
    """A valid PDF whose requested range is outside its actual page count."""
    def __init__(self, message: str, total_pages: int):
        super().__init__(message)
        self.total_pages = total_pages


def _normalize_date(raw: str | None) -> str | None:
    if not raw:
        return None
    text = " ".join(raw.replace("\xa0", " ").split()).strip(" .")
    text = re.sub(r"\bSept\b", "Sep", text, flags=re.I).replace(".", "") if text else text
    for fmt in ("%B %d, %Y", "%b %d, %Y", "%m/%d/%Y", "%Y-%m-%d", "%d %B %Y", "%d %b %Y", "%B %d %Y", "%b %d %Y"):
        try:
            return datetime.strptime(text, fmt).date().isoformat()
        except ValueError:
            continue
    return None


# Labels that only count at the start of a line. "Issued" mid-sentence is
# usually about another document ("OMB memorandum M-25-26 issued on May 2,
# 2025"), not this one.
_LINE_START_LABELS = {"date", "issued"}
_DATE_TEXT = (r"([A-Z][a-z]+\.?\s+\d{1,2},?\s+\d{4}|\d{1,2}\s+[A-Z][a-z]+\.?\s+\d{4}"
              r"|\d{1,2}/\d{1,2}/\d{4}|\d{4}-\d{2}-\d{2})")
# A letterhead date, optionally followed by an explicit signing timestamp.
# GSA supplements use "2/20/2026 | 11:48:46 GMT" before the older attached memo.
# Keep this anchored: narrative references and arbitrary suffixes are not dates.
_STANDALONE_DATE = re.compile(
    r"^[ \t]*([A-Za-z]{3,9}\.?\s+\d{1,2},?\s+\d{4}|\d{1,2}\s+[A-Za-z]{3,9}\s+\d{4}"
    r"|\d{1,2}/\d{1,2}/\d{4}|\d{4}-\d{2}-\d{2})"
    r"(?:[ \t]*\|[ \t]*(?:[01]\d|2[0-3]):[0-5]\d:[0-5]\d[ \t]+(?:GMT|UTC))?[ \t]*$",
    re.M,
)


def _standalone_date_matches(text: str) -> list[re.Match]:
    """Return the latest valid date of each adjacent date cluster on this page."""
    selected = []
    previous = None
    for match in _STANDALONE_DATE.finditer(text):
        normalized = _normalize_date(match.group(1))
        if normalized is None:
            continue
        if previous is not None and not text[previous.end():match.start()].strip():
            if normalized > (_normalize_date(selected[-1].group(1)) or ""):
                selected[-1] = match
        else:
            selected.append(match)
        previous = match
    return selected


def _standalone_date(text: str) -> str | None:
    matches = _standalone_date_matches(text)
    return _normalize_date(matches[0].group(1)) if matches else None


def _labeled_date(text: str, label: str) -> str | None:
    prefix = ((r"^\s*" if label.casefold() in _LINE_START_LABELS else r"\b")
              + rf"{re.escape(label)}(?:\s+date)?(?:\s*[:\-]\s*|\s+on\s+)")
    if label.casefold() == "effective":
        # DoD states the document's operative date as a direct sentence,
        # "Effective February 1, 2026, contracting officers shall use...".
        # A bare label must begin its line; a quoted or historical mid-sentence
        # "was effective ..." must not become this document's metadata.
        prefix = rf"^[ \t]*(?:\d+[.)]\s*)?{re.escape(label)}(?:\s+date)?(?:\s*[:\-]\s*|\s+on\s+|\s+)"
    pattern = re.compile(
        prefix + _DATE_TEXT,
        re.I | re.M,
    )
    match = pattern.search(text)
    return _normalize_date(match.group(1)) if match else None


# Relative dates require an explicit operative label, never a historical sentence.
_EFFECTIVE_RELATIVE = re.compile(
    r"^[ \t]*(?:\d+[.)]\s*)?effective(?:\s+date)?\s*:\s*"
    r"(?:immediately\b|(?:this\s+(?:PCD|deviation|CD)\s+is\s+)?effective\s+as\s+dated\b|as\s+dated\b)",
    re.I | re.M,
)


def _applicability_spans(text: str) -> list[tuple[int, int]]:
    """Matching lines, plus the scope paragraph after a standalone heading."""
    lines = text.splitlines(keepends=True)
    spans, offset = [], 0
    for i, line in enumerate(lines):
        content = line.rstrip("\r\n")
        cleaned = " ".join(content.split())
        if re.search(r"\b(applicability|applies to|applicable to)\b", cleaned, re.I):
            end = offset + len(content)
            if re.fullmatch(r"(?:\d+[.)]\s*)?APPLICABILITY\s*:?", cleaned, re.I):
                tail = end + len(line) - len(content)
                # Bounded to one paragraph; stop at the next numbered heading.
                for following in lines[i + 1:i + 13]:
                    if not following.strip() or re.match(r"\s*\d+[.)]\s+[A-Z][A-Z /&-]+:", following):
                        break
                    end = tail + len(following.rstrip("\r\n"))
                    tail += len(following)
            spans.append((offset, end))
        offset += len(line)
    return spans


def _extract_document_fields(page_texts: list[tuple[int, str]]) -> dict[str, Any]:
    joined = "\n".join(text for _, text in page_texts)
    applicability = [f"Page {page}: {' '.join(text[start:end].split())}"
                     for page, text in page_texts for start, end in _applicability_spans(text)]
    applicability_text = "\n".join(applicability[:12])
    if len(applicability_text) > 8192:
        applicability_text = applicability_text[:8160] + " [truncated]"
    issuance = (_labeled_date(joined, "Issued") or _labeled_date(joined, "Date")
                or next((date for _, text in page_texts if (date := _standalone_date(text))), None))
    effective = _labeled_date(joined, "Effective")
    if _EFFECTIVE_RELATIVE.search(joined) and (issuance is not None or effective is None):
        effective = issuance
    return {
        "issuance_date": issuance,
        "effective_date": effective,
        "expiration_date": _labeled_date(joined, "Expiration") or _labeled_date(joined, "Expires"),
        "applicability_text": applicability_text or None,
    }


def _has_outlined_text(page, reader, extracted_text: str | None = None) -> bool:
    """Recognize aligned runs of outlined letters in the document body.

    Tiny curves alone also describe seals and logos. Follow graphics transforms,
    then require consecutive glyph-sized shapes along substantial text lines.
    Compact emblems, repeated shapes, and page banners do not qualify. Withhold
    a page only when substantial outlined lettering accompanies sparse text;
    a small omitted phrase must not discard an otherwise usable page.
    """
    matrix = (1., 0., 0., 1., 0., 0.)
    stack, coordinates, glyphs = [], [], []
    curved = False
    bounds = getattr(page, "mediabox", None)
    bottom, top = (float(bounds.bottom), float(bounds.top)) if bounds is not None else (None, None)
    for operands, operator in ContentStream(page.get_contents(), reader).operations:
        if operator == b'q':
            stack.append(matrix)
        elif operator == b'Q':
            matrix = stack.pop() if stack else (1., 0., 0., 1., 0., 0.)
        elif operator == b'cm':
            a, b, c, d, e, f = map(float, operands)
            A, B, C, D, E, F = matrix
            matrix = (A*a + C*b, B*a + D*b, A*c + C*d, B*c + D*d,
                      A*e + C*f + E, B*e + D*f + F)
        elif operator in (b'm', b'l', b'c', b'v', b'y'):
            a, b, c, d, e, f = matrix
            for i in range(0, len(operands), 2):
                x, y = float(operands[i]), float(operands[i + 1])
                coordinates.append((a*x + c*y + e, b*x + d*y + f))
            curved |= operator in (b'c', b'v', b'y')
        elif operator in (b'f', b'f*', b'B', b'B*', b'n', b'S', b's'):
            if curved and coordinates and operator in (b'f', b'f*', b'B', b'B*'):
                x0, x1 = min(x for x, _ in coordinates), max(x for x, _ in coordinates)
                y0, y1 = min(y for _, y in coordinates), max(y for _, y in coordinates)
                width, height = x1 - x0, y1 - y0
                in_body = bottom is None or bottom + (top - bottom) * .1 < y0 < bottom + (top - bottom) * .85
                if in_body and .5 < width < 22 and 3 < height < 18 and .1 < width / height < 4:
                    glyphs.append((x0, y0, x1, y1))
            curved, coordinates = False, []
    rows = []
    for glyph in sorted(glyphs, key=lambda box: box[1]):
        if rows and glyph[1] - rows[-1][0][1] < 3:
            rows[-1].append(glyph)
        else:
            rows.append([glyph])
    substantial = []
    long_line = False
    for row in rows:
        runs = []
        for glyph in sorted(set(row)):
            if runs and glyph[0] - max(box[2] for box in runs[-1]) <= 18:
                runs[-1].append(glyph)
            else:
                runs.append([glyph])
        for run in runs:
            span = max(box[2] for box in run) - min(box[0] for box in run)
            if len(run) >= 40 and span >= 160:
                long_line = True
            if len(run) >= 15 and span >= 80:
                substantial.append(len(run))
    missing_glyphs = sum(substantial)
    if not (long_line or len(substantial) >= 2 and missing_glyphs >= 50):
        return False
    if extracted_text is None:
        extracted_text = page.extract_text() or ""
    readable = len("".join(extracted_text.split()))
    # Curved glyphs are a conservative estimate of omitted lettering. Requiring
    # at least one outlined glyph per three readable characters (25% of the
    # combined estimate) avoids classifying
    # an otherwise substantial extraction as unusable because of a small graphic
    # or a short outlined phrase.
    return missing_glyphs >= max(50, readable / 3)


def _read_pdf(
    body: bytes, *, page_start: int, page_end: int | None, allow_all_pages: bool = False
) -> tuple[str, str, list[str], dict[str, Any], int, int]:
    warnings: list[str] = []
    try:
        reader = PdfReader(io.BytesIO(body))
    except Exception as exc:
        return "", "error", [f"PDF parsing failed: {type(exc).__name__}: {exc}"], {}, 0, 0
    if reader.is_encrypted:
        try:
            unlocked = reader.decrypt("")
        except Exception:
            unlocked = 0
        if not unlocked:
            return "", "encrypted", ["The official PDF is encrypted and could not be extracted."], {}, 0, 0
    total = len(reader.pages)
    if total == 0:
        return "", "unextractable", ["The PDF contains no pages."], {}, 0, 0
    if page_start < 1 or page_start > total:
        raise PdfPageRangeError(f"page_start must be between 1 and {total}; this PDF has {total} page(s).", total)
    if allow_all_pages and page_end is None:
        end = total
    else:
        end = min(total, page_end if page_end is not None else min(total, page_start + 9))
    if end < page_start:
        raise UserInputError("page_end must be greater than or equal to page_start.")
    if not allow_all_pages and end - page_start + 1 > MAX_PDF_PAGES:
        raise UserInputError(f"A single call may retrieve at most {MAX_PDF_PAGES} pages.")
    pages: list[tuple[int, str]] = []
    empty = 0
    outlined_pages = 0
    extracted = 0
    for number in range(page_start, end + 1):
        try:
            page = reader.pages[number - 1]
            contents = page.get_contents()
            if contents is not None and len(contents.get_data()) > MAX_PDF_PAGE_STREAM_BYTES:
                raise RuntimeError("decoded page content exceeds the parser limit")
            text = page.extract_text() or ""
            try:
                is_outlined = _has_outlined_text(page, reader, extracted_text=text)
            except Exception as exc:
                is_outlined = False
                warnings.append(f"Page {number} outlined-text check failed: {type(exc).__name__}.")
            if is_outlined:
                outlined_pages += 1
                # Extractable fragments can retain deleted wording while the
                # replacement rule is drawn as outlines. Do not expose those
                # fragments as a usable account of this page's requirements.
                text = "[Parser notice: This page contains text drawn as outlines. Important words could not be extracted. Read the official PDF before deciding which rule applies.]"
                warnings.append(f"Page {number} contains outlined text that could not be recovered; important words may be missing. Consult the official PDF.")
            glyphs = re.findall(r"/(?:i?\d+)(?=/|\s|$)", text)
            if len(glyphs) >= 20 and text.count("/i255") >= 10 and sum(map(len, glyphs)) > len(text) * 0.5:
                raise UnreadableFontEncoding("unresolved glyph identifiers")
        except Exception as exc:
            warnings.append(f"Page {number} extraction failed: {type(exc).__name__}.")
            text = ""
            if isinstance(exc, UnreadableFontEncoding):
                warnings.append(f"Page {number} has unreadable font encoding; consult the official PDF for its text.")
        cleaned = text.strip()
        remaining = MAX_PDF_TEXT_CHARACTERS - extracted
        if len(cleaned) > remaining:
            cleaned = cleaned[:remaining]
            warnings.append(f"Extracted text reached the {MAX_PDF_TEXT_CHARACTERS}-character parser limit; request a smaller page range.")
        extracted += len(cleaned)
        if not cleaned:
            empty += 1
        pages.append((number, cleaned))
        if extracted >= MAX_PDF_TEXT_CHARACTERS:
            end = number
            break
    if page_start > 1 or end < total:
        warnings.append(f"Only pages {page_start} through {end} of {total} were examined; dates and applicability may appear elsewhere.")
    if empty + outlined_pages == len(pages):
        status = "unextractable"
        if empty == len(pages):
            warnings.append("Selected pages contain no extractable text and may be scanned images.")
    elif empty or outlined_pages or any("parser limit" in warning for warning in warnings):
        status = "partial"
        if empty:
            warnings.append(f"{empty} selected page(s) contained no extractable text.")
    else:
        status = "complete"
    numbered = "\n\n".join(f"[Page {page}]\n{text}" for page, text in pages)
    return numbered, status, warnings, _extract_document_fields(pages), total, end
