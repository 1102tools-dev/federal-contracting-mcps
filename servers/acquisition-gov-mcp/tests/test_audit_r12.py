"""Regression tests for December 14, 2026 silent-error and speed audit fixes."""
from __future__ import annotations

import asyncio
import gzip
from pathlib import Path

import httpx
import pytest
from mcp.server.mcpserver.exceptions import ToolError

import acquisition_gov_mcp.http as http_mod
import acquisition_gov_mcp.server as s
from acquisition_gov_mcp import _html, _pdf
from acquisition_gov_mcp._errors import GovernmentApiError
from test_server import NoWaitPacer, text_pdf


# --- HTML parsing & identity checks ------------------------------------------


@pytest.mark.p1
def test_parse_index_fails_closed_when_all_agency_deviations_missing():
    html = (
        b'<html><body><div class="content-card far-card">'
        b'<h3 class="far-title"><a href="/far-overhaul/far-part-deviation-guide/far-overhaul-part-10">'
        b"FAR Part 10</a></h3></div></body></html>"
    )
    with pytest.raises(RuntimeError, match="no agency deviations"):
        _html._parse_index(html, s.RFO_INDEX_URL)


@pytest.mark.p2
def test_parse_index_allows_empty_deviations_when_skip_warning_recorded():
    html = (
        b'<html><body><div class="content-card far-card">'
        b'<h3 class="far-title"><a href="/far-overhaul/far-part-deviation-guide/far-overhaul-part-10">'
        b"FAR Part 10</a></h3>"
        b'<details class="agency-deviations"><a href="https://example.com/offsite.pdf">Offsite</a></details>'
        b"</div></body></html>"
    )
    parts = _html._parse_index(html, s.RFO_INDEX_URL)
    assert len(parts) == 1
    assert parts[0]["agency_deviations"] == []
    assert any("outside permitted" in w for w in parts[0]["warnings"])


@pytest.mark.p1
@pytest.mark.parametrize("resource", ["faq", "policy_and_guidance"])
async def test_get_rfo_guidance_html_rejects_unverified_200_error_page(monkeypatch, resource):
    waf_html = b"<html><body><main><h1>Access Denied</h1><p>Reference #18.abc</p></main></body></html>"

    async def fake_fetch(url, *, allowed_types, max_bytes):
        return waf_html, "text/html", url

    monkeypatch.setattr(s, "_fetch_bytes", fake_fetch)
    with pytest.raises(GovernmentApiError, match="could not be verified") as excinfo:
        await s.get_rfo_guidance(resource)
    assert isinstance(excinfo.value, ToolError)


@pytest.mark.p2
def test_parse_html_document_date_scan_bounded_to_leading_8kb():
    early = (
        b"<html><body><main><h1>FAR Part 10</h1><p>Issued: October 1, 2025</p>"
        + b"<p>" + (b"x" * 10_000) + b"</p></main></body></html>"
    )
    late = (
        b"<html><body><main><h1>FAR Part 10</h1>"
        + b"<p>" + (b"x" * 10_000) + b"</p>"
        b"<p>Issued: October 1, 2025</p></main></body></html>"
    )
    assert _html._parse_html_document(early, part=10)["issuance_date"] == "2025-10-01"
    assert _html._parse_html_document(late, part=10)["issuance_date"] is None


# --- PDF parsing & date extraction -------------------------------------------


@pytest.mark.p1
def test_outlined_only_pdf_is_unextractable_without_zero_empty_warning(monkeypatch, fixtures):
    pdf_bytes = (fixtures / "nsf-part1-2026-09-13.pdf").read_bytes()
    monkeypatch.setattr(_pdf, "_has_outlined_text", lambda page, reader, extracted_text=None: True)
    _, status, warnings, _, _, _ = _pdf._read_pdf(pdf_bytes, page_start=1, page_end=1)
    assert status == "unextractable"
    assert not any("0 selected page(s)" in w for w in warnings)
    assert any("outlined text" in w for w in warnings)


@pytest.mark.p1
def test_partial_outlined_pdf_suppresses_zero_empty_warning(monkeypatch, fixtures):
    pdf_bytes = (fixtures / "nsf-part1-2026-09-13.pdf").read_bytes()
    calls = {"n": 0}

    def second_page_outlined(page, reader, extracted_text=None):
        calls["n"] += 1
        return calls["n"] == 2

    monkeypatch.setattr(_pdf, "_has_outlined_text", second_page_outlined)
    _, status, warnings, _, _, _ = _pdf._read_pdf(pdf_bytes, page_start=1, page_end=2)
    assert status == "partial"
    assert not any("0 selected page(s)" in w for w in warnings)
    assert any("Page 2 contains outlined text" in w for w in warnings)


@pytest.mark.p1
def test_outlined_detector_exception_preserves_extracted_text(monkeypatch, fixtures):
    pdf_bytes = (fixtures / "nsf-part1-2026-09-13.pdf").read_bytes()

    def boom(page, reader, extracted_text=None):
        raise ValueError("malformed graphics operand")

    monkeypatch.setattr(_pdf, "_has_outlined_text", boom)
    text, status, warnings, _, _, _ = _pdf._read_pdf(pdf_bytes, page_start=1, page_end=1)
    assert status == "complete"
    assert len(text) > 100
    assert any("outlined-text check failed: ValueError" in w for w in warnings)


@pytest.mark.p2
def test_outlined_detector_receives_extracted_text_without_second_extract(monkeypatch):
    received = []

    class Page:
        def __init__(self):
            self.extract_calls = 0

        def get_contents(self):
            return None

        def extract_text(self):
            self.extract_calls += 1
            return "Readable deviation text."

    page = Page()

    class Reader:
        is_encrypted = False
        pages = [page]

    def fake_outlined(p, r, extracted_text=None):
        received.append(extracted_text)
        return False

    monkeypatch.setattr(_pdf, "PdfReader", lambda _: Reader())
    monkeypatch.setattr(_pdf, "_has_outlined_text", fake_outlined)
    _, status, _, _, _, _ = _pdf._read_pdf(b"x", page_start=1, page_end=1)
    assert status == "complete"
    assert page.extract_calls == 1
    assert received == ["Readable deviation text."]


@pytest.mark.p1
def test_standalone_date_ignores_non_date_line_before_real_letterhead():
    text = "Part 19 2025\nMemorandum for Heads of Contracting Activities\nOctober 1, 2025"
    assert _pdf._standalone_date(text) == "2025-10-01"


@pytest.mark.p1
@pytest.mark.parametrize(
    "text,label,expected",
    [
        ("Effective: Oct. 1, 2025", "Effective", "2025-10-01"),
        ("Date: Sept. 30, 2025", "Date", "2025-09-30"),
        ("Issued: October 1 2025", "Issued", "2025-10-01"),
    ],
)
def test_labeled_date_accepts_abbreviated_month_periods_and_no_comma(text, label, expected):
    assert _pdf._labeled_date(text, label) == expected


@pytest.mark.p1
def test_effective_relative_does_not_overwrite_explicit_effective_with_none():
    fields = _pdf._extract_document_fields([(1, "Effective: February 1, 2026\nEffective: immediately")])
    assert fields["issuance_date"] is None
    assert fields["effective_date"] == "2026-02-01"


# --- Transport, gzip, error visibility, agency matching & TTL cache ----------


@pytest.mark.p1
@pytest.mark.parametrize(
    "status,headers,expected_match",
    [
        (429, {"Content-Encoding": "gzip", "Retry-After": "120"}, "limiting requests right now"),
        (404, {"Content-Encoding": "gzip", "Content-Type": "text/html"}, "HTTP 404 for this page"),
        (503, {"Content-Encoding": "gzip", "Content-Type": "text/html"}, r"\(error 503\)"),
    ],
)
async def test_compressed_error_responses_handled_before_body_check(monkeypatch, status, headers, expected_match):
    class RawGzipStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield gzip.compress(b"error body")

    def handler(request):
        return httpx.Response(status, headers=headers, stream=RawGzipStream())

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=False)
    monkeypatch.setattr(s, "_pacer", NoWaitPacer())
    monkeypatch.setattr(s, "_client", client)
    monkeypatch.setattr(s, "_prefer_system_curl", False)
    monkeypatch.setattr(s.shutil, "which", lambda _: None)
    try:
        with pytest.raises(GovernmentApiError, match=expected_match) as excinfo:
            await s._fetch_bytes(s.RFO_INDEX_URL, allowed_types=("text/html",), max_bytes=1000)
        assert isinstance(excinfo.value, ToolError)
    finally:
        await client.aclose()


@pytest.mark.p0
async def test_gzip_streaming_decompression_succeeds_and_blocks_zip_bomb(monkeypatch):
    payload = b"<html><body><main><h1>FAR Part 10</h1><p>Hello gzip.</p></main></body></html>"
    compressed = gzip.compress(payload)

    class GzipStream(httpx.AsyncByteStream):
        def __init__(self, raw: bytes):
            self.raw = raw

        async def __aiter__(self):
            for i in range(0, len(self.raw), 16):
                yield self.raw[i : i + 16]

    mode = {"raw": compressed}

    def handler(request):
        return httpx.Response(
            200,
            headers={"Content-Type": "text/html", "Content-Encoding": "gzip"},
            stream=GzipStream(mode["raw"]),
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=False)
    monkeypatch.setattr(s, "_pacer", NoWaitPacer())
    monkeypatch.setattr(s, "_client", client)
    monkeypatch.setattr(s, "_prefer_system_curl", False)
    monkeypatch.setattr(s.shutil, "which", lambda _: None)
    try:
        body, content_type, _ = await s._fetch_bytes(
            s.RFO_INDEX_URL, allowed_types=("text/html",), max_bytes=1024
        )
        assert body == payload and content_type == "text/html"

        # A tiny compressed bomb expanding past max_bytes must be rejected.
        mode["raw"] = gzip.compress(b"A" * 50_000)
        with pytest.raises(GovernmentApiError, match="exceeds"):
            await s._fetch_bytes(s.RFO_INDEX_URL, allowed_types=("text/html",), max_bytes=1024)
    finally:
        await client.aclose()


@pytest.mark.p1
async def test_curl_gzip_decompression_and_zip_bomb_cap(monkeypatch):
    payload = b"<html><body>curl gzip ok</body></html>"
    compressed = gzip.compress(payload)

    async def fake_curl(url, *, max_bytes):
        return (
            httpx.Response(200, headers={"Content-Type": "text/html", "Content-Encoding": "gzip"}),
            compressed,
        )

    monkeypatch.setattr(s, "_pacer", NoWaitPacer())
    monkeypatch.setattr(s, "_prefer_system_curl", True)
    monkeypatch.setattr(s, "_curl_once", fake_curl)
    monkeypatch.setattr(s.shutil, "which", lambda _: "/usr/bin/curl")
    body, _, _ = await s._fetch_bytes(s.RFO_INDEX_URL, allowed_types=("text/html",), max_bytes=1024)
    assert body == payload

    bomb = gzip.compress(b"B" * 50_000)

    async def fake_curl_bomb(url, *, max_bytes):
        return (
            httpx.Response(200, headers={"Content-Type": "text/html", "Content-Encoding": "gzip"}),
            bomb,
        )

    monkeypatch.setattr(s, "_curl_once", fake_curl_bomb)
    with pytest.raises(GovernmentApiError, match="exceeds"):
        await s._fetch_bytes(s.RFO_INDEX_URL, allowed_types=("text/html",), max_bytes=1024)


@pytest.mark.p1
def test_matching_agency_names_handles_mixed_case_acronyms():
    parts = [
        {
            "agency_deviations": [
                {"agency": "Department of Defense (DoD)"},
                {"agency": "DoD"},
                {"agency": "DOD"},
                {"agency": "Department of the Interior (DoI)"},
                {"agency": "DoI"},
                {"agency": "Agency (Draft)"},
                {"agency": "Other (Draft)"},
            ]
        }
    ]
    assert sorted(s._matching_agency_names(parts, "Department of Defense")) == [
        "DOD",
        "Department of Defense (DoD)",
        "DoD",
    ]
    assert sorted(s._matching_agency_names(parts, "Department of the Interior")) == [
        "Department of the Interior (DoI)",
        "DoI",
    ]
    # Ordinary title-case words in parens must not cross-alias unrelated agencies.
    assert sorted(s._matching_agency_names(parts, "Agency")) == ["Agency (Draft)"]


@pytest.mark.p1
async def test_curl_fallback_cooldown_expires_back_to_httpx(monkeypatch):
    now = {"t": 1000.0}
    monkeypatch.setattr(s.time, "monotonic", lambda: now["t"])
    httpx_calls = 0
    curl_calls = 0

    def handler(request):
        nonlocal httpx_calls
        httpx_calls += 1
        if httpx_calls == 1:
            raise httpx.ReadTimeout("transient stall", request=request)
        return httpx.Response(200, headers={"Content-Type": "text/html"}, content=b"httpx recovered")

    async def fake_curl(url, *, max_bytes):
        nonlocal curl_calls
        curl_calls += 1
        return httpx.Response(200, headers={"Content-Type": "text/html"}), b"curl fallback"

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=False)
    monkeypatch.setattr(s, "_pacer", NoWaitPacer())
    monkeypatch.setattr(s, "_client", client)
    monkeypatch.setattr(s, "_prefer_system_curl", False)
    monkeypatch.setattr(s, "_prefer_system_curl_until", 0.0)
    monkeypatch.setattr(s, "_curl_once", fake_curl)
    monkeypatch.setattr(s.shutil, "which", lambda _: "/usr/bin/curl")
    try:
        # 1st call: httpx times out -> falls back to curl & enters cooldown.
        body1, _, _ = await s._fetch_bytes(s.RFO_INDEX_URL, allowed_types=("text/html",), max_bytes=1000)
        assert body1 == b"curl fallback" and s._prefer_system_curl is True and curl_calls == 1

        # 2nd call within 5 min cooldown: uses curl directly.
        now["t"] += 60.0
        body2, _, _ = await s._fetch_bytes(s.RFO_INDEX_URL, allowed_types=("text/html",), max_bytes=1000)
        assert body2 == b"curl fallback" and curl_calls == 2 and httpx_calls == 1

        # 3rd call after 5 min cooldown: resets to httpx and recovers.
        now["t"] += s._CURL_FALLBACK_COOLDOWN_SECONDS
        body3, _, _ = await s._fetch_bytes(s.RFO_INDEX_URL, allowed_types=("text/html",), max_bytes=1000)
        assert body3 == b"httpx recovered" and s._prefer_system_curl is False and httpx_calls == 2
    finally:
        await client.aclose()


@pytest.mark.p1
async def test_in_memory_ttl_cache_deduplicates_index_html_and_pdf_fetches(monkeypatch, fixtures):
    now = {"t": 5000.0}
    monkeypatch.setattr(s.time, "monotonic", lambda: now["t"])
    index_bytes = (fixtures / "rfo-index.html").read_bytes()
    part10_bytes = (fixtures / "rfo-part-10.html").read_bytes()
    pdf_bytes = text_pdf("Page one text", "Page two text")
    source_id = _html._parse_index(index_bytes, s.RFO_INDEX_URL)[0]["agency_deviations"][0]["source_id"]
    fetches: list[str] = []

    async def fake_fetch(url, *, allowed_types, max_bytes):
        fetches.append(url)
        if url == s.RFO_INDEX_URL:
            return index_bytes, "text/html", url
        if url.endswith("/far-overhaul-part-10"):
            return part10_bytes, "text/html", url
        return pdf_bytes, "application/pdf", url

    monkeypatch.setattr(s, "_fetch_bytes", fake_fetch)

    # Index cached across list_rfo_parts + get_rfo_agency_deviation; PDF cached across pagination.
    await s.list_rfo_parts(part=10)
    await s.list_rfo_parts(part=12)
    await s.get_rfo_agency_deviation(source_id, page_start=1, page_end=1)
    await s.get_rfo_agency_deviation(source_id, page_start=2, page_end=2)
    # HTML part cached across cursor calls.
    await s.get_rfo_part(part=10)
    await s.get_rfo_part(part=10, cursor="0")

    assert fetches.count(s.RFO_INDEX_URL) == 1
    assert sum(1 for u in fetches if u.endswith("/far-overhaul-part-10")) == 1
    assert sum(1 for u in fetches if u.endswith(".pdf")) == 1

    # Advancing past TTL expires the cache.
    now["t"] += s.CACHE_TTL_SECONDS + 1.0
    await s.list_rfo_parts(part=10)
    assert fetches.count(s.RFO_INDEX_URL) == 2

    # clear_caches() forces immediate refetch.
    s.clear_caches()
    await s.list_rfo_parts(part=10)
    assert fetches.count(s.RFO_INDEX_URL) == 3


@pytest.mark.p2
async def test_http_admission_control_timeout_is_py310_compatible():
    async def slow_app(scope, receive, send):
        await asyncio.sleep(5)

    app = http_mod.AdmissionControl(slow_app)
    app.request_timeout = 0.05
    sent = []

    delivered = False

    async def receive():
        nonlocal delivered
        if not delivered:
            delivered = True
            return {"type": "http.request", "body": b"{}", "more_body": False}
        await asyncio.Event().wait()
        return {"type": "http.disconnect"}

    async def send(message):
        sent.append(message)

    scope = {"type": "http", "path": "/mcp", "method": "POST"}
    await app(scope, receive, send)
    assert any(m.get("type") == "http.response.start" and m.get("status") == 504 for m in sent)
    assert app.active == 0


@pytest.mark.p0
def test_acq8_section_cite_regex_resists_redos():
    """ACQ-8: repeated section symbols do not cause catastrophic backtracking."""
    import time

    started = time.monotonic()
    assert _html._section_number("§" * 45 + "x") is None
    assert time.monotonic() - started < 0.2
    assert _html._section_number("§ 15.305(a)(2)") == "15.305"


@pytest.mark.p2
async def test_acq7_curl_and_redirect_errors_raise_government_api_error(monkeypatch):
    """ACQ-7: redirect allowlist and curl error paths raise GovernmentApiError (ToolError)."""
    from mcp.server.mcpserver.exceptions import ToolError

    # 1. Redirect allowlist rejection in _validate_response_headers
    resp = httpx.Response(302, headers={"Location": "https://evil.example/x"})
    with pytest.raises(s.GovernmentApiError) as exc_info:
        s._validate_response_headers(resp, current=s.RFO_INDEX_URL, redirect_count=0, allowed_types=("text/html",), max_bytes=100)
    assert isinstance(exc_info.value, ToolError)

    # 2. Curl fallback unavailable
    monkeypatch.setattr(s.shutil, "which", lambda name: None)
    with pytest.raises(s.GovernmentApiError) as exc_info:
        await s._curl_once(s.RFO_INDEX_URL, max_bytes=100)
    assert isinstance(exc_info.value, ToolError)

    # 3. Curl exit 63 (filesize exceeded)
    class FakeProc:
        def __init__(self, rc, stdout=b"", stderr=b""):
            self.returncode = rc
            self.stdout = asyncio.StreamReader()
            self.stdout.feed_data(stdout)
            self.stdout.feed_eof()
            self.stderr = asyncio.StreamReader()
            self.stderr.feed_data(stderr)
            self.stderr.feed_eof()
        async def wait(self):
            return self.returncode
        def kill(self):
            pass

    monkeypatch.setattr(s.shutil, "which", lambda name: "/usr/bin/curl")
    async def fake_exec_63(*args, **kwargs):
        return FakeProc(63)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec_63)
    with pytest.raises(s.GovernmentApiError, match="exceeds the 100-byte limit") as exc_info:
        await s._curl_once(s.RFO_INDEX_URL, max_bytes=100)
    assert isinstance(exc_info.value, ToolError)

    # 4. Curl incomplete metadata
    async def fake_exec_meta(*args, **kwargs):
        return FakeProc(0, stdout=b"ok", stderr=b"STATUS:200\n")
    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec_meta)
    with pytest.raises(s.GovernmentApiError, match="incomplete response metadata") as exc_info:
        await s._curl_once(s.RFO_INDEX_URL, max_bytes=100)
    assert isinstance(exc_info.value, ToolError)

    # 5. Curl streaming byte cap exceeded
    async def fake_exec_big(*args, **kwargs):
        return FakeProc(0, stdout=b"x" * 200, stderr=b"STATUS:200\nTYPE:text/html\nREDIRECT:\n")
    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec_big)
    with pytest.raises(s.GovernmentApiError, match="exceeds the 100-byte limit") as exc_info:
        await s._curl_once(s.RFO_INDEX_URL, max_bytes=100)
    assert isinstance(exc_info.value, ToolError)
