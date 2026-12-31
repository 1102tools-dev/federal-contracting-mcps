"""The attachment reader (deploy/origin/attachment_reader.py), against small files made here.

First what it corrects for SAM.gov, one test per fault; then what the Grants.gov job
(deploy/origin/grants-gov-attachments/sync.py) reads with it, whose text must stay as recorded.

Needs pymupdf, python-docx, openpyxl, olefile and xlrd. No network.
"""
from __future__ import annotations

import datetime as dt
import importlib.util
import io
import json
import re
import shutil
import struct
import sys
import time
import types
import zipfile
from pathlib import Path

import pytest

for library in ("pymupdf", "docx", "openpyxl"):
    pytest.importorskip(library)
import docx
import openpyxl
import pymupdf

ROOT = Path(__file__).resolve().parents[1]


def load(name: str, path: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module  # its dataclasses look themselves up there
    spec.loader.exec_module(module)
    return module


reader = load("attachment_reader", "deploy/origin/attachment_reader.py")
SAM, GRANTS = reader.SOURCES["SAM.gov"], reader.SOURCES["Grants.gov"]
W = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'
WORDS = "The contractor shall inspect each pump in the plant and record the result. " * 6
CODED = "".join(chr(ord(char) - 29) if char != " " else "\x03" for char in WORDS)  # what such a font's text layer holds

needs_ocr = pytest.mark.skipif(not shutil.which("tesseract"), reason="tesseract is not installed")


def sam(data: bytes, name: str, **options):
    return reader.read(data, name, "SAM.gov", **options)


def grants(data: bytes, name: str, **options):
    return reader.read(data, name, "Grants.gov", **options)


def saved(doc) -> bytes:
    out = io.BytesIO()
    doc.save(out)
    return out.getvalue()


def pdf(*pages: str) -> bytes:
    doc = pymupdf.open()
    for text in pages:
        doc.new_page().insert_textbox((50, 50, 550, 750), text)
    return doc.tobytes()


def word(*paragraphs: str, xml: str = "") -> bytes:
    """A Word file; xml goes at the end of its last paragraph."""
    doc = docx.Document()
    for text in paragraphs:
        doc.add_paragraph(text)
    if xml:
        doc.paragraphs[-1]._p.append(docx.oxml.parse_xml(xml))
    return saved(doc)


def workbook(rows, **more) -> bytes:
    book = openpyxl.Workbook()
    for title, content in {"Sheet": rows, **more}.items():
        sheet = book.active if title == "Sheet" else book.create_sheet(title)
        for row in content:
            sheet.append(row)
    return saved(book)


def zipped(**files: bytes) -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as archive:
        for name, data in files.items():
            archive.writestr(name.replace("__", "."), data)
    return out.getvalue()


def rezipped(data: bytes, name: str, change) -> bytes:
    """An Office file with one of its parts changed."""
    out = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(data)) as old, zipfile.ZipFile(out, "w") as new:
        for entry in old.namelist():
            new.writestr(entry, change(old.read(entry)) if entry == name else old.read(entry))
    return out.getvalue()


def lined(*words: tuple[str, float], at: float = 0.3, size: float = 12, overrun: float = 0) -> bytes:
    """A PDF line of the given pieces, each (text, 1 to strike it out); at: the line's height in sizes above the base."""
    doc = pymupdf.open()
    sheet, x = doc.new_page(), 50.0
    for text, struck in words:
        sheet.insert_text((x, 100), text, fontsize=size)
        end = x + pymupdf.get_text_length(text, fontsize=size)
        if struck:
            sheet.draw_line((x, 100 - at * size), (end + overrun, 100 - at * size), width=0.6)
        x = end
    sheet.insert_text((50, 200), "The rest of the page has enough words that it is not taken for a scan.")
    return doc.tobytes()


def boxed(**boxes: bool) -> bytes:
    """A PDF page with a live checkbox before each label."""
    doc = pymupdf.open()
    sheet = doc.new_page()
    sheet.insert_text((50, 60), "Mark every statement that applies to your company before you send the offer.")
    for i, (label, checked) in enumerate(boxes.items()):
        sheet.insert_text((70, 110 + 30 * i), label.replace("_", " "))
        box = pymupdf.Widget()
        box.field_type, box.field_name, box.field_value = pymupdf.PDF_WIDGET_TYPE_CHECKBOX, f"box{i}", checked
        box.rect = pymupdf.Rect(50, 100 + 30 * i, 62, 112 + 30 * i)
        sheet.add_widget(box)
    return doc.tobytes()


def fillable(message: str, template: str, data: str = "") -> bytes:
    """A dynamic (XFA) form: a page with only a message, the wording in the form's own parts."""
    doc = pymupdf.open(stream=pdf(message))
    parts = []
    for name, xml in (("template", template), ("datasets", data)):
        if xml:
            packet = doc.get_new_xref()
            doc.update_object(packet, "<<>>")
            doc.update_stream(packet, xml.encode())
            parts.append(f"({name}) {packet} 0 R")
    form = doc.get_new_xref()
    doc.update_object(form, f"<</Fields [] /XFA [{' '.join(parts)}]>>")
    doc.xref_set_key(doc.pdf_catalog(), "AcroForm", f"{form} 0 R")
    return doc.tobytes()


def old_word(text: str) -> bytes:
    """The two streams of a Word 97 file that hold its text."""
    body = text.encode("utf-16-le")
    head = bytearray(0x400)
    struct.pack_into("<HH", head, 0, 0xA5EC, 0x00C1)
    struct.pack_into("<H", head, 0x0A, 0x0200)
    pieces = struct.pack("<II", 0, len(text)) + struct.pack("<HIH", 0, len(head), 0)
    struct.pack_into("<II", head, 0x01A2, 0, 5 + len(pieces))
    return bytes(head) + body, b"\x02" + struct.pack("<I", len(pieces)) + pieces


# --- What it corrects for SAM.gov: Word --------------------------------------------


def test_word_text_boxes_form_fields_and_nested_tables_are_read_where_they_stand() -> None:
    doc = docx.Document()
    doc.add_paragraph("Overview")
    table = doc.add_table(rows=1, cols=2)
    table.cell(0, 0).text = "Site"
    table.cell(0, 1).add_table(rows=1, cols=1).cell(0, 0).text = "nested value"
    beside = doc.add_paragraph("Beside the box")
    beside._p.append(docx.oxml.parse_xml(
        f'<w:r {W} xmlns:mc="http://schemas.openxmlformats.org/markup-compatibility/2006" xmlns:v="urn:schemas-microsoft-com:vml"><mc:AlternateContent>'
        '<mc:Choice Requires="wps"><w:txbxContent><w:p><w:r><w:t>In the box</w:t></w:r></w:p></w:txbxContent></mc:Choice>'
        '<mc:Fallback><w:pict><v:textbox><w:txbxContent><w:p><w:r><w:t>In the box</w:t></w:r></w:p></w:txbxContent></v:textbox></w:pict></mc:Fallback>'
        '</mc:AlternateContent></w:r>'))
    doc.add_paragraph("Due on ")._p.append(docx.oxml.parse_xml(f'<w:sdt {W}><w:sdtContent><w:r><w:t>May 4, 2027</w:t></w:r></w:sdtContent></w:sdt>'))
    doc.add_paragraph("Afterwards")
    assert sam(saved(doc), "a.docx") == ("Overview\nSite | nested value\nBeside the box\nIn the box\nDue on May 4, 2027\nAfterwards", 0, 0, "ok", 3)


def test_a_word_table_stays_in_place_and_a_merged_cell_comes_once() -> None:
    doc = docx.Document()
    doc.add_paragraph("Before")
    table = doc.add_table(rows=2, cols=3)
    table.cell(0, 0).merge(table.cell(0, 2)).text = "Deadlines"
    for i, value in enumerate(("First round", "September 30", "2027")):
        table.cell(1, i).text = value
    doc.add_paragraph("After")
    assert sam(saved(doc), "a.docx").text == "Before\nDeadlines\nFirst round | September 30 | 2027\nAfter"


def test_inserted_wording_and_form_entries_stand_in_their_places() -> None:
    def field(kind: str) -> str:
        return f'<w:r {W}><w:fldChar w:fldCharType="begin"><w:ffData>{kind}</w:ffData></w:fldChar></w:r>'

    doc = docx.Document()
    line = doc.add_paragraph("Offers are due ")
    line._p.append(docx.oxml.parse_xml(f'<w:ins {W}><w:r><w:t>July 3 </w:t></w:r></w:ins>'))
    line.add_run("at noon.")
    for kind, label in (('<w:checkBox><w:default w:val="0"/><w:checked/></w:checkBox>', " Small business "), ('<w:checkBox><w:default w:val="0"/></w:checkBox>', " Large business "),
                        ('<w:ddList><w:result w:val="1"/><w:listEntry w:val="Net 15"/><w:listEntry w:val="Net 30"/></w:ddList>', " terms")):
        if not label.startswith(" Large"):
            line = doc.add_paragraph()
        line._p.append(docx.oxml.parse_xml(field(kind)))
        line.add_run(label)
    doc.add_paragraph()._p.append(docx.oxml.parse_xml(f'<w:r {W}><w:sym w:font="Wingdings" w:char="F0FE"/><w:t> Yes </w:t><w:sym w:font="Wingdings" w:char="F0A8"/><w:t> No</w:t></w:r>'))
    assert sam(saved(doc), "a.docx").text.split("\n") == ["Offers are due July 3 at noon.", "\u2612 Small business \u2610 Large business", "Net 30 terms", "\u2612 Yes \u2610 No"]


def test_a_paragraph_with_a_hyphen_that_does_not_break_comes_once() -> None:
    data = word("Use the 2", xml=f"<w:r {W}><w:noBreakHyphen/><w:t>inch valve.</w:t></w:r>")
    assert sam(data, "a.docx").text == "Use the 2-inch valve."


def test_deleted_and_struck_wording_in_word_is_left_out() -> None:
    doc = docx.Document()
    line = doc.add_paragraph("Due ")
    line.add_run("May 1").font.strike = True
    line._p.append(docx.oxml.parse_xml(f"<w:del {W}><w:r><w:delText>June 2</w:delText></w:r></w:del>"))
    line._p.append(docx.oxml.parse_xml(f"<w:ins {W}><w:r><w:t>July 3</w:t></w:r></w:ins>"))
    assert re.fullmatch(re.escape(reader.STRUCK_FILE) + r"\nDue\s+July 3", sam(saved(doc), "a.docx").text)


def test_deleted_and_struck_wording_can_be_kept() -> None:
    doc = docx.Document()
    line = doc.add_paragraph("Due ")
    line.add_run("May 1 ").font.strike = True
    line._p.append(docx.oxml.parse_xml(f"<w:del {W}><w:r><w:delText xml:space='preserve'>June 2 </w:delText></w:r></w:del>"))
    line._p.append(docx.oxml.parse_xml(f"<w:ins {W}><w:r><w:t>July 3</w:t></w:r></w:ins>"))
    table = doc.add_table(1, 1)
    table.cell(0, 0).text = "Old row"
    table.rows[0]._tr.get_or_add_trPr().append(docx.oxml.parse_xml(f"<w:del {W}/>"))
    assert sam(saved(doc), "a.docx", word_strikes=False).text == "Due May 1 June 2 July 3\nOld row"
    assert sam(saved(doc), "a.docx", word_strikes=True) == sam(saved(doc), "a.docx") and "July 3" in sam(saved(doc), "a.docx").text
    rtf = rb"{\rtf1\ansi Due {\strike May 1 }{\deleted June 2 }{\revised July 3}}"
    assert sam(rtf, "a.rtf", word_strikes=False).text == "Due May 1 June 2 July 3"


def test_an_old_word_file_says_what_cannot_be_told(monkeypatch) -> None:
    head, table = old_word("Offers are due May 4.\rBring two copies.")
    assert reader.word97_text(head, table) == "Offers are due May 4.\nBring two copies."
    monkeypatch.setattr(reader, "real_ext", lambda data, ext: ext)
    monkeypatch.setattr(reader, "doc_text", lambda data: reader.word97_text(head, table))
    assert sam(b"\xd0\xcf", "a.doc").text == (
        "[Old Word format (.doc): struck-out or deleted wording cannot be told apart from current wording in this text.]\nOffers are due May 4.\nBring two copies.")
    assert "Old Word format" not in grants(b"\xd0\xcf", "a.doc").text


@pytest.mark.parametrize("marked, expected", [
    (rb"Due {\strike May 1 }July 3", "Due July 3"),
    (rb"Due {\deleted\revauthdel1 May 1 }{\revised July 3}", "Due July 3"),
    (rb"Due \strike May 1\strike0  July 3", "Due July 3"),
    (rb"Due {\striked1 May 1}\plain  July 3", "Due July 3"),
    (rb"\strike All of this line\par\strike0 July 3", "July 3"),
])
def test_struck_and_deleted_wording_in_rtf_is_left_out(marked, expected) -> None:
    data = rb"{\rtf1\ansi " + marked + b"}"
    first, _, text = sam(data, "a.rtf").text.partition("\n")
    assert first == reader.STRUCK_FILE and " ".join(text.split()) == expected
    assert "Struck-out" not in sam(rb"{\rtf1\ansi Due {\strike0 July} 3}", "a.rtf").text


# As Word writes it: font and style tables, a header, a run for every edit (so words are split), codes at the end.
WORD_RTF = (rb"""{\rtf1\adeflang1025\ansi\ansicpg1252\uc1\adeff0\deff0\stshfdbch31505{\fonttbl{\f0\fbidi \froman\fcharset0\fprq2{\*\panose 02020603050405020304}Times New Roman;}
{\f3\fbidi \froman\fcharset2\fprq2 Symbol;}}{\colortbl;\red0\green0\blue0;}{\stylesheet{\ql \li0\ri0 \snext0 Normal;}{\*\cs10 \additive Default Paragraph Font;}}
{\*\rsidtbl \rsid8334448}{\*\generator Microsoft Word 16.0;}{\info{\title Vendor questions}{\author A. Person}}\paperw12240
{\header \pard\plain {\rtlch\fcs1 \af0 \ltrch\fcs0 \insrsid1 Page header}\par}{\footer Page {\field{\*\fldinst PAGE}{\fldrslt 1}}\par}
\pard\plain \ltrpar\ql {\rtlch\fcs1 \af0 \ltrch\fcs0 \insrsid8334448 \hich\af31506\dbch\af31505\loch\f31506 3. Incumbent: Is this requirem}{\rtlch\fcs1 \af0 \ltrch\fcs0 \insrsid8334448
\hich\af31506\dbch\af31505\loch\f31506 ent currently performed under contract?}{\rtlch\fcs1 \af0 \ltrch\fcs0 \insrsid1
\par The contractor\rquote s caf\'e9 \u8212\'97 open \u8220"daily\u8221".
\par }\trowd\cellx100\cellx200 \pard\intbl {CLIN\cell Price\cell }{\row }\trowd \pard\intbl {0001\cell $5\cell }{\row }\pard
{\*\shppict{\pict{\*\picprop}\pngblip 89504e470d0a1a0a}}{\nonshppict{\pict\wmetafile8 0100090000}}{\object\objemb{\*\objclass Package}{\*\objdata 0105}{\result {\pict 01}}}
See {\field{\*\fldinst { HYPERLINK "https://example.gov" }}{\fldrslt {\ul the site}}} for \{details\}.\par
{\*\themedata 504b030414}{\*\datastore 0105000002}}""")


@pytest.mark.parametrize("read", [sam, grants])
def test_a_word_rtf_file_is_read_as_its_wording(read) -> None:
    assert read(WORD_RTF, "Vendor Questions.rtf")[:4] == (
        "3. Incumbent: Is this requirement currently performed under contract?\nThe contractor\u2019s caf\u00e9 \u2014 open \u201cdaily\u201d.\n"
        "CLIN | Price |\n0001 | $5 |\nSee the site for {details}.", 0, 0, "ok")


@pytest.mark.parametrize("codes, expected", [
    (rb"Go \u-10179?\u-8704? now", "Go \U0001f600 now"),  # a character past U+FFFF, in two halves
    (rb"Half \u-10179? now", "Half \ufffd now"),
    (rb"\uc2 A \u8212\'81\'5cB", "A \u2014B"),
    (rb"\ansicpg932 \'93\'fa\'96{\'7b}", "\u65e5\u672c"),
    (rb"\ansicpg932 \'83X \'83\'58", "\u30b9 \u30b9"),  # the second byte written as itself
    (rb"\ansicpg99999 caf\'e9", "caf\u00e9"),
    (rb"A {\pict\wmetafile8\bin6 {{}\a{}B", "A B"),  # bytes of data, with braces that are none
    (rb"A \bin-4 B", "A B"),
])
def test_characters_and_data_in_rtf(codes, expected) -> None:
    for read in (sam, grants):
        assert read(rb"{\rtf1\ansi " + codes + b"}", "a.rtf")[:4] == (expected, 0, 0, "ok")


def test_text_boxes_in_rtf_are_read_after_their_paragraph_or_row() -> None:
    def box(words: bytes) -> bytes:
        return (rb"{\shp{\*\shpinst\shpleft1{\sp{\sn pib}{\sv {\pict 0102}}}{\shptxt \pard " + words + rb"\par}}"
                rb"{\shprslt{\*\do\dptxbx{\dptxbxtext " + words + rb"\par}}}}")

    body = (rb"{\rtf1\ansi{\header " + box(b"Page 6") + rb"}The due " + box(b"2. NOTICE DATE") + rb"date is May 4.\par A\cell " + box(rb"x\cell y\cell\row")
            + rb"B\cell\row Last " + box(rb"In {\strike no}one") + rb"line}")
    text = sam(body, "a.rtf").text
    assert text == f"{reader.STRUCK_FILE}\nThe due date is May 4.\n2. NOTICE DATE\nA | B |\nx | y |\nLast line\nIn one"
    assert grants(body, "a.rtf").text == "The due date is May 4.\nA | B |\nLast line"
    assert sam(rb"{\rtf1\ansi Cut {\shp{\*\shpinst{\shptxt off", "a.rtf").text == "Cut\noff"


def test_only_rtf_is_read_as_rtf() -> None:
    codes = "How to write {\\rtf1\\ansi \\b bold}\nin a file\n"
    for read in (sam, grants):
        assert read(codes.encode(), "a.txt").text.strip() == codes.strip()
        assert read(WORD_RTF, "a.txt").text.startswith("{\\rtf1\\adeflang1025")
        assert read(word("Really Word"), "a.rtf").text == "Really Word" and "A page" in read(pdf("A page"), "a.rtf").text
        assert read(WORD_RTF, "a.doc").text == read(WORD_RTF, "a.rtf").text


# --- What it corrects for SAM.gov: Excel -------------------------------------------


def test_blank_cells_keep_values_under_their_headings() -> None:
    data = workbook([["CLIN", "Installation", "Accounts"], [None, "Navy Yard", 1], ["0002", None, 7]])
    assert sam(data, "a.xlsx").text == "=== Sheet: Sheet ===\nCLIN | Installation | Accounts\n| Navy Yard | 1\n0002 | | 7"


def test_rows_past_a_thousand_are_read_and_nothing_false_is_said() -> None:
    read = sam(workbook([[f"Item {i}", i] for i in range(2500)]), "a.xlsx")
    assert read.status == "ok" and "Item 2499 | 2499" in read.text and "truncated" not in read.text and "too long" not in read.text
    book = openpyxl.Workbook()  # six filled rows and formatting far below them
    for i in range(6):
        book.active.append([f"Row {i}"])
    book.active.cell(1500, 1).font = openpyxl.styles.Font(bold=True)
    assert sam(saved(book), "a.xlsx").text.count("\n") == 6


def test_a_workbook_past_the_limit_says_what_is_left_out() -> None:
    read = sam(workbook([[f"Item {i}", i] for i in range(500)], Far=[["first"], ["last"]]), "a.xlsx", limits=reader.Limits(workbook_chars=1000))
    kept = read.text.count("Item")
    assert read.status == "ok_cut" and 0 < kept < 500 and "\n\n=== Sheet: Far ===\nfirst\nlast\n\n" in read.text
    assert read.text.endswith(f"\n\n[This file is too long to be read whole. Left out: {500 - kept} rows of the sheet Sheet. Open the original on SAM.gov.]")


def test_long_sheets_share_the_limit_and_short_ones_are_whole() -> None:
    long = [[f"Item {i}", i] for i in range(500)]
    read = sam(workbook([["a", None, "c"], [None, "b", None]], One=long, Two=long, Wide=[["x" * 900], ["y"]], Last=[["end"]]), "a.xlsx", limits=reader.Limits(workbook_chars=2000))
    parts = read.text.split("\n\n")
    assert [part.split("\n")[0] for part in parts[:-1]] == [f"=== Sheet: {name} ===" for name in ("Sheet", "One", "Two", "Wide", "Last")]
    assert parts[0].endswith("a | | c\n| b") and parts[4].endswith("\nend")  # blanks keep their places in a sheet that is whole
    one, two = parts[1].count("Item"), parts[2].count("Item")
    assert one == two > 20 and parts[3].endswith("x" * 900)  # the first row is there however long it is
    assert parts[5] == f"[This file is too long to be read whole. Left out: {500 - one} rows of the sheet One; {500 - two} rows of the sheet Two; 1 row of the sheet Wide. Open the original on SAM.gov.]"


def test_a_sheet_that_is_larger_than_it_says_is_read_whole() -> None:
    data = rezipped(workbook([["a", "b"], ["c", "d"], ["e", "f"]]), "xl/worksheets/sheet1.xml",
                    lambda xml: re.sub(rb'<dimension ref="[^"]*"', b'<dimension ref="A1"', xml))
    assert b'ref="A1"' in zipfile.ZipFile(io.BytesIO(data)).read("xl/worksheets/sheet1.xml")
    assert sam(data, "a.xlsx").text == "=== Sheet: Sheet ===\na | b\nc | d\ne | f"


def test_a_cell_with_an_empty_style_does_not_lose_the_workbook() -> None:
    data = rezipped(workbook([["Item", 5]]), "xl/worksheets/sheet1.xml", lambda xml: xml.replace(b'<c r="B1"', b'<c r="B1" s=""'))
    assert b's=""' in zipfile.ZipFile(io.BytesIO(data)).read("xl/worksheets/sheet1.xml")
    assert sam(data, "a.xlsx").text == "=== Sheet: Sheet ===\nItem | 5"


# --- What it corrects for SAM.gov: PDF ---------------------------------------------


def test_joined_letters_are_letters() -> None:
    assert sam("nonpro\ufb01t o\ufb03ce sta\ufb00 applica\u019fon".encode(), "a.txt").text == "nonprofit office staff application"
    doc = pymupdf.open()
    doc.new_page().insert_htmlbox((50, 50, 550, 700), "<p>The o\ufb03ce \ufb01les the speci\ufb01cations of the plant with the contracting sta\ufb00 every month.</p>")
    text = sam(doc.tobytes(), "a.pdf").text
    assert "office files the specifications" in " ".join(text.split()) and not re.search("[\ufb00-\ufb06]", text)


def test_a_form_that_only_says_it_needs_adobe_reader_gives_its_wording() -> None:
    message = "The document you are trying to load requires Adobe Reader 8 or higher. You may not have it installed."
    template = "<template><subform><draw><value><text>Contract Pricing</text></value></draw></subform></template>"
    data = '<xfa:datasets xmlns:xfa="http://www.xfa.org/schema/xfa-data/1.0/"><xfa:data><Offeror>Acme</Offeror></xfa:data></xfa:datasets>'
    read = sam(fillable(message, template, data), "form.pdf")
    assert read.status == "ok" and "Contract Pricing" in read.text and "Offeror: Acme" in read.text and "requires Adobe Reader" not in read.text
    read = sam(fillable(message, "<template><subform/></template>"), "form.pdf")
    assert read.status == "no_text_extracted" and read.text == f"--- Page 1 ---\n{reader.PLACEHOLDER_PAGE_TEXT}"


def test_the_coded_letter_rule_finds_moved_codes_and_nothing_else() -> None:
    assert reader.is_shifted(CODED) and reader.is_unreadable(CODED, SAM)
    assert reader.is_shifted("Page 7 of 50\n" + "The offeror certifies the following.\n" + CODED[:80])  # one paragraph of a page
    for good in (WORDS, WORDS.upper(), "Las solicitudes deben presentarse antes del cierre de la convocatoria. " * 9,
                 "MDP PNL 2A 480V 3PH 4W XFMR T-1 75KVA CBL 4#3/0 GND BKR 225A SWGR DWG E-101 RTU-3 VFD MCC-B " * 9,  # a drawing
                 "1005-01-128-9936 RFL,M4 EA 12 WPN SYS BRKT MTG NSN PN 9349000 QTY SRL CNTRL PNL HRNS ASSY " * 9,  # an equipment list
                 "EPBX ESR FAR GPS IBT GSM FTS GFE EMT ENTR EPS Electronic Digital Private Branch Exchange"):  # "GPS" and "IBT" are "for" and "has", moved by one
        assert not reader.is_unreadable(good, SAM), good[:40]
    assert reader.is_lettered("MDP PNL XFMR SWGR CNTRL BRKT DWGS HRNS ASSY MTGS " * 9)  # Grants.gov's rule took them for coded


@pytest.mark.parametrize("bad", [CODED, "".join(chr(1 + i % 25) for i in range(400))])
def test_coded_and_control_code_pages_go_to_ocr_or_are_replaced(monkeypatch, bad) -> None:
    pages = iter((WORDS, bad))
    monkeypatch.setattr(reader, "page_text", lambda *_: next(pages))
    data = pdf("one", "two")
    monkeypatch.setattr(reader, "OCR_AVAILABLE", False)
    read = sam(data, "a.pdf")
    assert read.status == "partly_unreadable" and (read.pages, read.scanned) == (2, 1)
    assert read.text == f"--- Page 1 ---\n{WORDS.strip()}\n\n--- Page 2 ---\n{reader.UNREADABLE_PAGE}"
    monkeypatch.setattr(reader, "OCR_AVAILABLE", True)
    monkeypatch.setattr(reader, "ocr_png_bytes", lambda *_: "Remove and salvage the gates.")
    read = sam(data, "a.pdf")
    assert read.status == "ok_ocr" and read.text.endswith(
        "--- Page 2 ---\n[This page was read from an image. Check figures against the original file.]\nRemove and salvage the gates.")


def test_a_page_with_only_its_number_keeps_its_own_words_unless_ocr_finds_more(monkeypatch) -> None:
    doc = pymupdf.open(stream=pdf(WORDS))
    doc.new_page().insert_text((50, 60), "ZX0000-27-Q-0001 Page 2 of 2")
    monkeypatch.setattr(reader, "OCR_AVAILABLE", True)
    monkeypatch.setattr(reader, "ocr_png_bytes", lambda png, seconds: "ZXO000-27-Q-0001 Page 2 of 2 _")
    read = sam(doc.tobytes(), "a.pdf")
    assert read.status == "ok" and read.text.endswith("--- Page 2 ---\nZX0000-27-Q-0001 Page 2 of 2")
    monkeypatch.setattr(reader, "ocr_png_bytes", lambda png, seconds: "ZX0000-27-Q-0001 Page 2 of 2 " + WORDS)
    read = sam(doc.tobytes(), "a.pdf")
    assert read.status == "ok_ocr" and f"--- Page 2 ---\n{reader.OCR_PAGE}\nZX0000" in read.text


@needs_ocr
def test_a_scanned_page_is_read_with_ocr_and_says_so() -> None:
    source = pymupdf.open(stream=pdf("Salmon hatchery repairs on the coast. " * 8))
    doc = pymupdf.open(stream=pdf(WORDS))
    doc.new_page().insert_image((0, 0, 595, 842), stream=source[0].get_pixmap(dpi=200).tobytes("png"))
    read = sam(doc.tobytes(), "scan.pdf")
    first, _, second = read.text.partition("--- Page 2 ---\n")
    assert (read.status, read.pages, read.scanned) == ("ok_ocr", 2, 1)
    assert reader.OCR_PAGE not in first and second.startswith(f"{reader.OCR_PAGE}\n") and "hatchery" in second


def test_live_checkboxes_show_their_state_beside_their_label() -> None:
    lines = sam(boxed(Small_business=True, Large_business=False), "a.pdf").text.split("\n")
    assert "\u2612 Small business" in lines and "\u2610 Large business" in lines
    assert not any(re.fullmatch(r"\W?\d?\W?", line) for line in lines)  # the sign drawn in the box is not left as a digit
    assert "\u2612" not in grants(boxed(Small_business=True), "a.pdf").text


def test_a_flattened_form_that_keeps_its_marks_gets_no_checkbox_note() -> None:
    form = ["AMENDMENT OF SOLICITATION/MODIFICATION OF CONTRACT", "11. THIS ITEM ONLY APPLIES TO AMENDMENTS OF SOLICITATIONS"]
    assert reader.CHECKBOXES in sam(pdf("\n".join([*form, "X", "is extended, is not extended."])), "a.pdf").text
    assert reader.CHECKBOXES not in sam(pdf("\n".join([*form, "[ x] is extended, [ ] is not extended."])), "a.pdf").text


def test_a_checkbox_with_an_empty_state_is_not_checked() -> None:
    doc = pymupdf.open(stream=boxed(Small_business=True), filetype="pdf")
    for widget in doc[0].widgets():
        doc.xref_set_key(widget.xref, "AS", "/")
    text = sam(saved(doc), "a.pdf").text
    assert "\u2612" not in text and "\u2610 Small business" in text


@pytest.mark.parametrize("title", [
    "AMENDMENT OF SOLICITATION/MODIFICATION OF CONTRACT\n4. REQUISITION/PURCHASE REQ. NO.\n11. THIS ITEM ONLY APPLIES TO AMENDMENTS OF SOLICITATIONS",
    "SOLICITATION/CONTRACT/ORDER FOR COMMERCIAL PRODUCTS AND COMMERCIAL SERVICES\nOFFEROR TO COMPLETE BLOCKS 12, 17, 23, 24, & 30\n10. SET ASIDE",
    "CLASSIFICATION (When filled in):\nDEPARTMENT OF DEFENSE\nCONTRACT SECURITY CLASSIFICATION SPECIFICATION\na. FACILITY SECURITY CLEARANCE REQUIRED",
])
def test_a_flattened_checkbox_form_says_its_boxes_are_not_read(title) -> None:
    note = "[This form has checkboxes. This text lists every option and does not show which boxes are checked. Open the original file to see the selections.]"
    assert sam(pdf(WORDS, title), "a.pdf").text.split("--- Page 2 ---\n")[1].startswith(f"{note}\n") and note not in sam(pdf(WORDS), "a.pdf").text
    assert sam(word(*title.split("\n")), "a.docx").text.startswith(f"{note}\n")
    assert note not in sam(word(*title.split("\n"), "\u2612 IS EXTENDED \u2610 IS NOT EXTENDED"), "a.docx").text  # these states can be read
    doc = pymupdf.open(stream=boxed(IS_EXTENDED=True))
    doc[0].insert_textbox((50, 300, 550, 500), title)
    live = sam(doc.tobytes(), "a.pdf").text
    assert "\u2612 IS EXTENDED" in live and note not in live
    assert "SF 30" not in live and note not in sam(pdf("The amendment (SF 30, Amendment of Solicitation/Modification of Contract) must be signed. " * 3), "a.pdf").text


def test_struck_wording_in_a_pdf_stays_until_it_is_switched_on() -> None:
    data = lined(("Closing Date: ", 0), ("December 17, 2026", 1), ("January 19, 2027", 0))
    assert "December 17, 2026January 19, 2027" in sam(data, "a.pdf").text and "Struck-out" not in sam(data, "a.pdf").text
    text = sam(data, "a.pdf", strikes=True).text
    assert "December" not in text and "January 19, 2027" in text and text.startswith(reader.STRUCK_FILE) and reader.STRUCK_PAGE in text
    assert "December" not in grants(data, "a.pdf").text and "December" in grants(data, "a.pdf", strikes=False).text


# --- Limits -------------------------------------------------------------------------


def test_a_file_that_takes_too_long_gives_no_text(monkeypatch) -> None:
    monkeypatch.setattr(reader, "word_text", lambda *_: time.sleep(30))
    started = time.monotonic()
    assert sam(word("a"), "a.docx", limits=reader.Limits(parse_seconds=0.5)) == ("", 0, 0, "parse_timeout", 3)
    assert time.monotonic() - started < 10


def test_a_long_scan_has_few_page_pictures_waiting(monkeypatch) -> None:
    waiting, most = [], [0]
    submit = reader.ThreadPoolExecutor.submit

    def counted(pool, *work):
        job = submit(pool, *work)
        waiting.append(job)
        most[0] = max(most[0], sum(not one.done() for one in waiting))
        return job

    monkeypatch.setattr(reader.ThreadPoolExecutor, "submit", counted)
    monkeypatch.setattr(reader, "OCR_AVAILABLE", True)
    monkeypatch.setattr(reader, "ocr_png_bytes", lambda *_: (time.sleep(0.02), WORDS)[1])
    text, pages, scanned, status = reader.pdf_text(pdf(*[""] * 60), reader.SOURCES["SAM.gov"], False, reader.Limits(), lambda *_: None)
    assert (pages, scanned, status, len(waiting)) == (60, 60, "ok_ocr", 60) and text.count(reader.OCR_PAGE) == 60
    assert most[0] <= 2 * reader.OCR_WORKERS
    # Large drawings go two at a time, and one that is over the limit by itself is still read.
    for wide, at_once in ((48, 2), (200, 1)):
        waiting.clear()
        most[0] = 0
        doc = pymupdf.open()
        for _ in range(4):
            doc.new_page(width=wide * 72, height=36 * 72)
        monkeypatch.setattr(pymupdf.Page, "get_pixmap", lambda *_a, **_k: types.SimpleNamespace(tobytes=lambda _kind: b""))
        read = reader.pdf_text(doc.tobytes(), reader.SOURCES["SAM.gov"], False, reader.Limits(), lambda *_: None)
        assert read[0].count(reader.OCR_PAGE) == 4 and most[0] == at_once


def test_a_pdf_whose_ocr_hangs_gives_its_text_layer_and_says_what_is_missing(monkeypatch) -> None:
    monkeypatch.setattr(reader, "OCR_AVAILABLE", True)
    monkeypatch.setattr(reader, "ocr_png_bytes", lambda *_: time.sleep(60))
    monkeypatch.setattr(reader, "SPARE_SECONDS", 0)
    read = sam(pdf(WORDS, ""), "a.pdf", limits=reader.Limits(ocr_seconds=1, ocr_page_seconds=0.5))
    assert read.status == "parse_timeout_partial" and "inspect each pump" in read.text
    assert read.text.endswith("--- [OCR did not finish on page 2 \u2014 open original on SAM.gov] ---")


def test_a_file_that_takes_too_much_memory_or_ends_the_reader_gives_no_text(monkeypatch) -> None:
    monkeypatch.setattr(reader, "word_text", lambda *_: time.sleep(30))
    assert sam(word("a"), "a.docx", limits=reader.Limits(memory_bytes=1000)) == ("", 0, 0, "worker_error:out_of_memory", 3)
    monkeypatch.setattr(reader, "word_text", lambda *_: reader.os._exit(9))
    assert sam(word("a"), "a.docx") == ("", 0, 0, "worker_error:ended_early", 3)


def test_a_text_past_the_limit_is_cut_and_says_so() -> None:
    limits = reader.Limits(text_chars=1000)
    read = sam(b"0123456789" * 500, "a.xml", limits=limits)
    assert read.status == "ok_cut" and read.text.endswith(
        "\n\n[This file is too long to be read whole. Left out: everything after the first 1,000 characters. Open the original on SAM.gov.]")
    read = sam(pdf(*[WORDS] * 9), "a.pdf", limits=limits)
    assert read.status == "ok_cut" and read.text.count("--- Page") == 3 and "Left out: pages 4 to 9." in read.text


def test_a_file_that_cannot_be_read_says_why_and_gives_no_text() -> None:
    for name, data, status in (("a.pdf", b"%PDF-1.4 broken", "pdf_error:"), ("a.docx", b"PK\x03\x04 broken", "docx_error:"), ("a.xlsx", zipped(a__txt=b"x"), "xlsx_error:"),
                               ("a.ppt", b"\x00", "legacy_office_skipped:.ppt"), ("a.xyz", b"\x00\x01", "unsupported_ext:.xyz"), ("a.docx", word(""), "no_text_extracted")):
        read = sam(data, name)
        assert read.text == "" and read.status.startswith(status), (name, read)


# --- What the Grants.gov job's text must stay ----------------------------------------


def docx_with_everything() -> bytes:
    doc = docx.Document()
    line = doc.add_paragraph("the name ")
    line.add_run("a").font.strike = True
    line.add_run("nd position due ")
    line.add_run("May 1").font.strike = True
    line._p.append(docx.oxml.parse_xml(f'<w:r {W}><w:sym w:font="Wingdings" w:char="F0FE"/><w:t> yes</w:t></w:r>'))
    line._p.append(docx.oxml.parse_xml(f'<w:r {W}><w:fldChar w:fldCharType="begin"><w:ffData><w:checkBox><w:checked/></w:checkBox></w:ffData></w:fldChar></w:r>'))
    table = doc.add_table(rows=2, cols=3)
    table.cell(0, 0).merge(table.cell(0, 2)).text = "Deadlines"
    table.cell(1, 1).text = "September 30"
    doc.add_paragraph("Rate ")._p.append(docx.oxml.parse_xml(
        f'<w:r {W}><w:object><o:OLEObject xmlns:o="urn:schemas-microsoft-com:office:office" ProgID="Equation.DSMT4"/></w:object></w:r>'))
    return saved(doc)


def formatted_book() -> bytes:
    book = openpyxl.Workbook()
    for row in (["Topic", None, "Open", "Share", "Due", "Cost"], [], ["One", None, None, 0.25, dt.datetime(2026, 12, 31), 1234.5], ["Two", None, "yes", None, None, None]):
        book.active.append(row)
    book.active["D3"].number_format, book.active["E3"].number_format, book.active["F3"].number_format = "0%", "m/d/yyyy", '"$"#,##0.00'
    hidden = book.create_sheet("Lists")
    hidden["A1"], hidden.sheet_state = "choice", "hidden"
    return saved(book)


MESSAGE = "The document you are trying to load requires Adobe Reader 8 or higher. You may not have it installed."
MENU = "1. Review\n2. Get Ready\n3. Prepare\n4. Learn\n5. Submit"
FILES = {
    "plain.pdf": pdf(WORDS), "no type": pdf(WORDS), "short.pdf": pdf("Amendment 1: due date moved."), "blank.pdf": pdf(""), "several.pdf": pdf(WORDS, "", WORDS),
    "menu.pdf": pdf(*(f"Page {i} has its own words\n{MENU}\n{WORDS}" for i in range(7))), "coded.pdf": pdf(WORDS.translate(str.maketrans("abcdefghijklmnopqrstuvwxyz", "cdefghijklmnopqrstuvwxyzab"))),
    "split.pdf": pdf("An organiza-\ntion and a long-\nterm plan. Regula-\ntion. A cost-\nshare. " + WORDS),
    "struck.pdf": lined(("Closing Date: ", 0), ("December 17, 2026", 1), ("January 19, 2027", 0)), "within.pdf": lined(("within", 0), (" thirty ", 1), ("sixty days", 0)),
    "under.pdf": lined(("Closing Date: ", 0), ("December 17, 2026", 1), at=-0.12), "rule.pdf": lined(("Problem Statement", 1), overrun=300),
    "stray.pdf": lined(("prepa", 0), ("r", 1), ("ation of the plan", 0)), "letters.pdf": lined(("www.", 0), ("onr", 1), ("nre.navy", 0)),
    "form.pdf": fillable(MESSAGE, "<template><subform><draw><value><text>Estimated Funding</text></value></draw><draw><value><text>" + "A1b2" * 200 + "</text></value></draw></subform></template>"),
    "empty form.pdf": fillable(MESSAGE, "<template><subform/></template>"), "message.pdf": pdf(MESSAGE), "boxes.pdf": boxed(Small_business=True, Large_business=False),
    "broken.pdf": b"%PDF-1.4 broken /Encrypt",
    "sf30.pdf": pdf("AMENDMENT OF SOLICITATION/MODIFICATION OF CONTRACT\n11. THIS ITEM ONLY APPLIES TO AMENDMENTS OF SOLICITATIONS\n" + WORDS),
    "all.docx": docx_with_everything(), "plain.docx": word("salmon", "hatchery"), "empty.docx": word(""), "broken.docx": b"PK\x03\x04 broken",
    "formats.xlsx": formatted_book(), "long.xlsx": workbook([[f"County {i}", "urban"] for i in range(1500)]), "empty.xlsx": workbook([]),
    "a.txt": "nonpro\ufb01t \uf0b7 one\n\uf0a7\ttwo".encode(), "empty.txt": b" ", "a.rtf": rb"{\rtf1\ansi Due {\strike May 1 }{\deleted June 2 }July 3\par \'95 Next}",
    "a.html": b"<html><head><title>T</title></head><body><script>x</script><p>salmon <b>hatchery</b></p><table><tr><td>A</td><td>B</td></tr></table></body></html>",
    "page.txt": b"<!doctype html><p>salmon</p>", "a.xyz": b"\x00\x01", "a.ppt": b"\x00",
}


# What the Grants.gov job gave when it still had its own reader (December 2026): {file: [text, status]}, without OCR.
# A stored file is not read again when this reader changes, so a change here makes old and new files differ.
RECORDED = json.loads((ROOT / "tests/fixtures/grants_gov/attachment_texts.json").read_text())


@pytest.mark.parametrize("name", FILES)
def test_grants_gov_text_is_as_recorded(monkeypatch, name) -> None:
    monkeypatch.setattr(reader, "OCR_AVAILABLE", False)
    read = grants(FILES[name], name)
    assert [read.text, read.status] == RECORDED[name]


def test_a_long_workbook_is_cut_as_recorded() -> None:
    read = grants(FILES["long.xlsx"], "long.xlsx", limits=reader.Limits(workbook_chars=1000))
    assert [read.text, read.status] == RECORDED["long.xlsx, cut at 1000"] and read.text.endswith("Open the original on Grants.gov.]")


@needs_ocr
def test_a_scanned_page_among_others_for_grants_gov() -> None:
    doc = pymupdf.open(stream=pdf(WORDS))
    picture = pymupdf.open(stream=pdf("Salmon hatchery grants for the coast. " * 8))[0].get_pixmap(dpi=200).tobytes("png")
    doc.new_page().insert_image((0, 0, 595, 842), stream=picture)
    read = grants(doc.tobytes(), "scan.pdf")
    first, _, second = read.text.partition("--- Page 2 ---")
    assert read.status == "ok_ocr" and reader.OCR_PAGE not in first and second.startswith(f"\n{reader.OCR_PAGE}\n") and "hatchery" in second


def test_the_ends_of_struck_wording_and_what_takes_its_place() -> None:
    assert "110 days. Please" in grants(lined(("110", 0), ("8", 1), (" days. P", 0), ("p", 1), ("lease", 0)), "a.pdf").text
    doc = pymupdf.open(stream=lined(("until 5:00PM Eastern Time, ", 0), ("4", 1), (" July 2027.", 0)))
    doc[0].insert_text((50 + pymupdf.get_text_length("until 5:00PM Eastern Time, ", fontsize=12) - 3, 92), "12", fontsize=10)
    text = grants(doc.tobytes(), "redline.pdf").text
    assert "Eastern Time, 12 July 2027." in text and text.count("12") == 1


def test_a_highlight_box_and_a_strikeout_comment() -> None:
    def line(text: str):
        doc = pymupdf.open()
        doc.new_page().insert_text((50, 100), text, fontsize=12)
        return doc, doc[0], doc[0].search_for("March 3, 2027")[0]

    doc, sheet, where = line("Applications are due on March 3, 2027 at the latest, by electronic mail.")
    sheet.draw_line((where.x0, 97.5), (where.x1, 97.5))
    sheet.draw_line((where.x0, 95), (where.x1, 95))
    assert "March 3, 2027" in grants(doc.tobytes(), "a.pdf").text
    doc, sheet, where = line("Applications are due on March 3, 2027 May 9, 2027 at the latest, by electronic mail.")
    sheet.add_strikeout_annot(where)
    text = grants(doc.tobytes(), "a.pdf").text
    assert "May 9, 2027" in text and "March" not in text


def test_footnotes_equations_and_diagrams_in_word() -> None:
    from docx.opc.packuri import PackURI
    from docx.opc.part import Part
    m = 'xmlns:m="http://schemas.openxmlformats.org/officeDocument/2006/math"'
    doc, office = docx.Document(), "http://schemas.openxmlformats.org/officeDocument/2006/relationships"

    def part(name: str, kind: str, xml: str) -> str:
        return doc.part.relate_to(Part(PackURI(name), "application/xml", xml.encode(), doc.part.package), f"{office}/{kind}")

    part("/word/footnotes.xml", "footnotes", f'<w:footnotes {W}><w:footnote w:type="separator" w:id="0"><w:p/></w:footnote>'
         '<w:footnote w:id="1"><w:p><w:r><w:t>Within 45 business days.</w:t></w:r></w:p></w:footnote></w:footnotes>')
    diagram = part("/word/diagrams/data1.xml", "diagramData", '<d:dataModel xmlns:d="http://schemas.openxmlformats.org/drawingml/2006/diagram" xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main">'
                   '<d:ptLst><d:pt type="doc"/><d:pt><d:t><a:p><a:r><a:t>Phase 1: apply</a:t></a:r></a:p></d:t></d:pt><d:pt type="pres"/></d:ptLst></d:dataModel>')
    line = doc.add_paragraph("An emergency application")
    line._p.append(docx.oxml.parse_xml(f'<w:r {W}><w:footnoteReference w:id="1"/></w:r>'))
    line.add_run(" may be sent.")
    doc.add_paragraph("Stability ")._p.append(docx.oxml.parse_xml(
        f'<m:oMath {m}><m:r><m:t>3\u00d7</m:t></m:r><m:sSup><m:e><m:r><m:t>10</m:t></m:r></m:e><m:sup><m:r><m:t>-10</m:t></m:r></m:sup></m:sSup>'
        '<m:r><m:t>/</m:t></m:r><m:rad><m:deg/><m:e><m:r><m:t>t</m:t></m:r></m:e></m:rad></m:oMath>'))
    doc.add_paragraph("Steps")._p.append(docx.oxml.parse_xml(
        f'<w:r {W}><w:drawing><d:relIds xmlns:d="http://schemas.openxmlformats.org/drawingml/2006/diagram" xmlns:r="{office}" r:dm="{diagram}"/></w:drawing></w:r>'))
    lines = ["An emergency application[footnote 1] may be sent.", "[Footnote 1: Within 45 business days.]", "Stability 3\u00d710^(-10)/sqrt(t)", "Steps", "Phase 1: apply"]
    assert grants(saved(doc), "a.docx").text.split("\n") == sam(saved(doc), "a.docx").text.split("\n") == lines


def test_a_sheet_keeps_its_formats_and_says_what_is_hidden_or_too_sparse() -> None:
    assert sam(formatted_book(), "a.xlsx").text == (
        "=== Sheet: Sheet ===\nTopic | Open | Share | Due | Cost\nOne | | 25% | 2026-12-31 | $1,234.50\nTwo | yes\n\n" f"=== Sheet: Lists ===\n{reader.HIDDEN_SHEET}\nchoice")
    book = openpyxl.Workbook()
    for i in range(1, 30):
        book.active.cell(i, i, "x")
    assert reader.BLANKS_LEFT_OUT in sam(saved(book), "a.xlsx", limits=reader.Limits(workbook_chars=300)).text


@pytest.mark.parametrize("value, code, expected", [
    (0.155, "0%", "15.5%"), (0.5, "0.00%", "50.00%"), (1500, "#,##0", "1,500"), (-20, '"$"#,##0_);("$"#,##0)', "-$20"), (3.0, "General", "3"),
    (0.1 + 0.2, None, "0.3"), (2026, "0", "2026"), (dt.datetime(2026, 5, 1, 17, 0), "m/d/yy h:mm", "2026-05-01 17:00"), (True, None, "TRUE"), ("00123", "@", "00123")])
def test_a_cell_is_shown_by_its_format(value, code, expected) -> None:
    assert reader.shown(value, code) == expected


def test_split_words_are_joined_and_compounds_are_not() -> None:
    text = "An organiza-\ntion and a long-\nterm plan. Regula-\ntion. A cost-\nshare. Sub-\nrecipients pay subrecipients. Visit a-b.gov/long-\nterm. non-\nfederal pre-\naward"
    assert reader.join_split_words(text) == ("An organization\nand a long-\nterm plan. Regulation.\nA cost-\nshare. Subrecipients\npay subrecipients. "
                                             "Visit a-b.gov/long-\nterm. non-\nfederal pre-\naward")


def test_signs_of_symbol_fonts_are_plain_and_notes_name_the_source() -> None:
    signs = "\uf0b7 one\n \uf0a7\ttwo\n\uf02d three\n\uf0fc four\n\uf06f five\n\u03bf six\n\x98 seven\n\u25aa eight\nTab 1 \uf02d Forms, angle \u03bf"
    assert reader.clean_text(signs, SAM) == "\u2022 one\n \u2022\ttwo\n- three\n\u2713 four\n\u2610 five\n\u2022 six\n\u2022 seven\n\u25aa eight\nTab 1 - Forms, angle \u03bf"
    note = "--- [OCR did not finish on page 2 \u2014 open original on SAM.gov] ---"
    assert reader.clean_text(note, SAM) == note and reader.clean_text(note, GRANTS) == "--- [OCR did not finish on page 2 \u2014 open the original on Grants.gov] ---"


def test_a_menu_beside_every_page_is_kept_once() -> None:
    text = "".join(f"--- Page {i} ---\nPage {i} has its own words\n{MENU}\n" for i in range(1, 8))
    done = reader.drop_menus(text)
    assert done.count("2. Get Ready") == 1 and all(f"Page {i} has its own words" in done for i in range(1, 8))


def test_html_is_text_for_grants_gov_and_stays_as_it_is_for_sam_gov() -> None:
    assert grants(FILES["a.html"], "a.html").text.split("\n")[0] == "salmon hatchery" and sam(FILES["a.html"], "a.html").text == FILES["a.html"].decode()
    main = f"<body><nav>menu</nav><main><p>{WORDS * 2}</p></main><footer>foot</footer></body>".encode()
    assert reader.read_html(main, page=True)[0] == (WORDS * 2).strip()
    hidden = bytes([0x5A, *(0x5A ^ byte for byte in b"loi@nih.gov")]).hex()
    assert reader.read_html(f'<p>To <a data-cfemail="{hidden}">[email&#160;protected]</a></p>'.encode())[0] == "To loi@nih.gov"


def test_a_zip_gives_its_documents_and_what_was_left_out() -> None:
    skipped: list[dict] = []
    members = reader.unpack(zipped(plan__docx=word("salmon"), photo__jpg=b"\xff\xd8\xff", inner__zip=zipped(a__txt=b"x")), "all.zip", skipped=skipped)
    assert [name for name, _ in members] == ["all.zip/plan.docx", "all.zip/inner.zip/a.txt"]
    assert skipped == [{"filename": "all.zip/photo.jpg", "status": "skipped_ext:.jpg"}]
    assert reader.unpack(b"%PDF", "a.pdf") == [("a.pdf", b"%PDF")]


# --- Beside the jobs ------------------------------------------------------------------


def test_it_is_installed_before_the_jobs() -> None:
    updater = (ROOT / "deploy/origin/update.sh").read_text()
    pair = '"deploy/origin/attachment_reader.py:attachment_reader.py"'
    assert updater.count(pair) == 1 and updater.index(pair) < min(updater.index(f'"deploy/origin/{job}/sync.py:') for job in ("sam-attachments", "grants-gov-attachments"))
    source = (ROOT / "deploy/origin/attachment_reader.py").read_text()
    assert not re.search(r"^\s*(?:import|from) (?:httpx|urllib|requests|socket|sqlite3)|sync\.py|/opt/|/var/", source, re.M)
