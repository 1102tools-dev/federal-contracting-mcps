"""2026-12-21 sweep fixes (P2/P3, asked for): section cites with en dashes or
alternates, parent section numbers, the default PDF window's truncation flag,
tool descriptions that state the enforced rules, and the off-site link warning
on agency-filtered deviation lists."""
import pytest

import acquisition_gov_mcp.server as s
from test_server import call, sources, text_pdf  # noqa: F401  (pytest fixture)

PART_15 = b"""<!doctype html><html><body><main>
<h1>FAR Overhaul Part 15</h1>
<h2>Subpart 15.4 Contract Pricing</h2>
<h3>15.408 Documentation.</h3><p>Parent section text.</p>
<h4>15.408-1 Prenegotiation objectives.</h4><p>First subsection text.</p>
<h4>15.408-2 Documenting the negotiation.</h4><p>Second subsection text.</p>
<h3>15.409 Next section.</h3><p>Not part of 15.408.</p>
<h3>6.103 Other than full and open competition.</h3><p>Parent.</p>
<h4>6.103-1 Only one responsible source.</h4><p>One source text.</p>
<h4>52.212-4 Terms and Conditions\xe2\x80\x94Commercial Products and Commercial Services.</h4>
<p>Clause text. (End of clause)</p><p>Alternate I (Nov 2021). Substitute paragraph (c).</p>
<h4>52.212-5 [Reserved]</h4>
</main></body></html>"""


def section(query):
    return s._extract_section(s._main_content(PART_15), query)


# 1. En dashes and alternates in section cites.

@pytest.mark.p2
@pytest.mark.parametrize("query,number", [
    ("6.103\u20131", "6.103-1"), ("6.103\u20141", "6.103-1"), ("FAR 6.103\u20111(a)", "6.103-1"),
    ("52.212\u20134", "52.212-4"), ("52.212-4 Alt I", "52.212-4"), ("52.212-4, Alternate II", "52.212-4"),
    ("FAR 52.212-4 alt. III", "52.212-4"), ("52.212-4(c) Alt IV", "52.212-4"),
])
def test_dashes_and_alternates_resolve_the_base_section(query, number):
    assert s._section_number(query) == number


@pytest.mark.p2
@pytest.mark.parametrize("query,alternate", [
    ("52.212-4 Alt I", "I"), ("52.212-4, Alternate II", "II"), ("52.212\u20134 alt. iii", "III"),
    ("52.212-4", None), ("15.305 Proposal evaluation", None), ("52.212-4 Alt Z", None),
])
def test_alternate_is_read_from_section_cite(query, alternate):
    assert s._section_alternate(query) == alternate


@pytest.mark.p2
def test_en_dash_and_alternate_sections_return_text():
    assert section("6.103\u20131").startswith("6.103-1 Only one responsible source.")
    text = section("52.212-4 Alt I")
    assert text.startswith("52.212-4 Terms and Conditions") and "Alternate I (Nov 2021)" in text


@pytest.mark.p2
async def test_get_rfo_part_says_alternates_are_inside_the_base_clause(monkeypatch):
    async def fetch(url, **kw):
        assert url.endswith("/far-overhaul-part-52")
        return PART_15.replace(b"Part 15", b"Part 52"), "text/html", url
    monkeypatch.setattr(s, "_fetch_bytes", fetch)
    result = await s.get_rfo_part(part=52, section="52.212-4 Alt I")
    assert result["content"].startswith("52.212-4 Terms and Conditions")
    assert result["section"] == "52.212-4 Alt I"
    assert any(w.startswith("Alternate I of 52.212-4 isn't a separate heading") for w in result["warnings"])
    plain = await s.get_rfo_part(part=52, section="52.212-4")
    assert plain["content"] == result["content"]
    assert not any("Alternate" in w for w in plain["warnings"])


# 2. A parent section number returns that section, subsections included.

@pytest.mark.p2
def test_parent_section_number_returns_the_parent_section():
    text = section("15.408")
    assert text.startswith("15.408 Documentation.\nParent section text.")
    assert "15.408-2 Documenting the negotiation." in text and "15.409" not in text
    assert section("FAR 6.103").startswith("6.103 Other than full and open competition.")
    # Subsections and real ambiguity are unchanged.
    assert section("15.408-1").startswith("15.408-1 Prenegotiation objectives.")
    with pytest.raises(ValueError, match="multiple headings"):
        section("and")


# 3. The default ten-page window says when pages were left out.

def eleven_page_fetch(index_bytes):
    pdf = text_pdf(*[f"Page {n} text." for n in range(1, 13)])
    async def fetch(url, **kw):
        if url == s.RFO_INDEX_URL:
            return index_bytes, "text/html", url
        return pdf, "application/pdf", url
    return fetch


@pytest.mark.p2
async def test_default_page_window_flags_left_out_pages(monkeypatch, fixtures):
    index = (fixtures / "rfo-index.html").read_bytes()
    monkeypatch.setattr(s, "_fetch_bytes", eleven_page_fetch(index))
    source_id = s._parse_index(index, s.RFO_INDEX_URL)[0]["agency_deviations"][0]["source_id"]
    default = await s.get_rfo_agency_deviation(source_id)
    assert (default["total_pages"], default["page_end"]) == (12, 10)
    assert default["text_truncated"] is True
    assert "Pages 11 through 12 were left out; call again with page_start=11 to read them." in default["warnings"]
    # A range the caller chose, or the whole document, is not truncated.
    chosen = await s.get_rfo_agency_deviation(source_id, page_start=1, page_end=3)
    assert chosen["text_truncated"] is False and not any("left out" in w for w in chosen["warnings"])
    rest = await s.get_rfo_agency_deviation(source_id, page_start=11)
    assert rest["page_end"] == 12 and rest["text_truncated"] is False


# 4. Tool descriptions state the rules the tools enforce.

@pytest.mark.p3
async def test_descriptions_state_enforced_rules():
    tools = {t.name: t.description for t in await s.mcp.list_tools()}
    assert "agency or part is required" in tools["list_rfo_agency_deviations"]
    assert "limit: 1-250" in tools["list_rfo_agency_deviations"]
    assert "max_characters: 1000-40000" in tools["get_rfo_part"]
    assert "agency-deviation-" in tools["get_rfo_agency_deviation"] and "25 pages" in tools["get_rfo_agency_deviation"]
    assert "part: 1-53" in tools["list_rfo_parts"] and "YYYY-MM-DD" in tools["list_rfo_parts"]
    assert "faq, policy_and_guidance, deviation_guidance" in tools["get_rfo_guidance"]


# 6. The off-site link warning shows only when the agency filter could match it.

def index_with_offsite_link(fixtures):
    return (fixtures / "rfo-index.html").read_bytes().replace(
        b"</details>",
        b'<a href="https://www.sec.gov/rfo-part-10.pdf">Securities and Exchange Commission (SEC) deviation</a></details>', 1)


@pytest.mark.p3
@pytest.mark.parametrize("agency,shown", [
    ("GSA", False), ("NASA", False), ("SEC", True), ("Securities and Exchange", True), (None, True),
])
async def test_offsite_link_warning_only_when_relevant(monkeypatch, fixtures, agency, shown):
    body = index_with_offsite_link(fixtures)
    async def fetch(url, **kw):
        return body, "text/html", url
    monkeypatch.setattr(s, "_fetch_bytes", fetch)
    args = {"agency": agency} if agency else {"part": 10}
    result = await s.list_rfo_agency_deviations(**args)
    skipped = [w for w in result["warnings"] if "skipped" in w]
    assert bool(skipped) is shown
    # The card's skipped-link labels never appear in list_rfo_parts results.
    parts = await s.list_rfo_parts(part=10)
    assert all("skipped_link_agencies" not in item for item in parts["results"])
