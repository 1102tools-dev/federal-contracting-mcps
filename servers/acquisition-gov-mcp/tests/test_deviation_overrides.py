"""Acquisition.gov's own misfiled deviation links and dates (hand-kept overrides, 2026-12-21)."""
from __future__ import annotations

import pytest

import acquisition_gov_mcp.server as s
from acquisition_gov_mcp import _html
from test_server import text_pdf

UP = "https://www.acquisition.gov/sites/default/files/page_file_uploads/"


def _card(part: int, links: list[tuple[str, str]]) -> str:
    anchors = "".join(f'<a href="{href}" title="{agency}">{agency}</a>' for agency, href in links)
    return (f'<div class="content-card far-card"><h3 class="far-title">'
            f'<a href="/far-overhaul/far-part-deviation-guide/far-overhaul-part-{part}">FAR Part {part}</a></h3>'
            f'<details class="agency-deviations">{anchors}</details></div>')


INDEX = ("<html><body>" + "".join([
    _card(9, [("Securities and Exchange Commission (SEC)", "/sites/default/files/page_file_uploads/SEC_RFO_Deviation_Part-9and42.pdf")]),
    _card(42, [
        ("Securities and Exchange Commission (SEC)",
         "https://login.staging.acquisition.gov/sites/default/files/page_file_uploads/SEC_RFO_Deviation_Part-9and42.pdf"),
        ("United States Department of Agriculture (USDA)", "/sites/default/files/page_file_uploads/USDA_RFO_Deviation_Part-12.pdf"),
        ("Department of Homeland Security (DHS)", "/sites/default/files/page_file_uploads/DHS_RFO_Deviation_Part-42.pdf"),
        ("General Services Administration (GSA)", "/sites/default/files/page_file_uploads/GSA_RFO_Deviation_Part-42_Supplement_1.pdf"),
    ]),
    _card(43, [("Social Security Administration (SSA)",
                "/sites/default/files/page_file_uploads/SSA_RFO_Deviaiton_Parts-14-19-25-32-37-41-43-47and53.pdf")]),
]) + "</body></html>").encode()


def _by_part(part: int) -> dict:
    return next(item for item in _html._parse_index(INDEX, s.RFO_INDEX_URL) if item["part"] == part)


def test_sec_part_42_staging_link_is_listed_on_the_real_host():
    part42 = _by_part(42)
    sec = [d for d in part42["agency_deviations"] if "SEC" in d["agency"]]
    assert [d["source_url"] for d in sec] == [UP + "SEC_RFO_Deviation_Part-9and42.pdf"]
    assert sec[0]["source_id"] == _by_part(9)["agency_deviations"][0]["source_id"]
    assert part42["warnings"] == []
    assert len(part42["agency_deviations"]) == 4


def test_usda_part_42_is_not_the_part_12_memo():
    usda = next(d for d in _by_part(42)["agency_deviations"] if "USDA" in d["agency"])
    assert usda["source_url"] == UP + "USDA_RFO_Deviation_Part-42.pdf"
    assert any("Part 12 memo" in w for w in usda["warnings"])


def test_ssa_part_43_is_its_part_43_memo_not_the_multi_part_memo():
    ssa = _by_part(43)["agency_deviations"]
    assert [d["source_url"] for d in ssa] == [UP + "SSA_RFO_Deviation_Part-6-11-18-39-43.pdf"]


def test_known_effective_dates_are_set_on_the_index_entries():
    dates = {d["agency"]: d["effective_date"] for d in _by_part(42)["agency_deviations"]}
    assert dates["Department of Homeland Security (DHS)"] == "2025-11-03"
    assert dates["General Services Administration (GSA)"] == "2026-11-16"
    assert dates["Securities and Exchange Commission (SEC)"] is None


async def test_get_uses_the_override_date_and_says_when_no_date_is_stated(monkeypatch):
    s.clear_caches()
    pdf = text_pdf("MEMORANDUM", "Effective Date. This deviation is effective November 3, 2099.")

    async def fake_fetch(url, *, allowed_types, max_bytes):
        return (INDEX, "text/html", url) if url == s.RFO_INDEX_URL else (pdf, "application/pdf", url)

    monkeypatch.setattr(s, "_fetch_bytes", fake_fetch)
    by_agency = {d["agency"]: d for d in _by_part(42)["agency_deviations"]}
    gsa = await s.get_rfo_agency_deviation(by_agency["General Services Administration (GSA)"]["source_id"])
    assert gsa["effective_date"] == "2026-11-16"
    s.clear_caches()
    blank = text_pdf("MEMORANDUM", "No dates here.")

    async def fake_blank(url, *, allowed_types, max_bytes):
        return (INDEX, "text/html", url) if url == s.RFO_INDEX_URL else (blank, "application/pdf", url)

    monkeypatch.setattr(s, "_fetch_bytes", fake_blank)
    sec = await s.get_rfo_agency_deviation(by_agency["Securities and Exchange Commission (SEC)"]["source_id"])
    assert sec["effective_date"] is None
    assert any("date not stated" in w for w in sec["warnings"])
    s.clear_caches()
