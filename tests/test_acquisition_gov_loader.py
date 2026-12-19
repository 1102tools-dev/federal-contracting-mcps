"""Offline cases for the hosted Acquisition.gov D1 loader (no Cloudflare, no network).

Runs scripts/load_acquisition_gov.py against the small recording
deploy/acquisition-gov/test/fixture_recording.py writes. Needs the
acquisition-gov-mcp package's dependencies (the loader parses with it):

    uv run --frozen --python 3.12 --project servers/acquisition-gov-mcp --with pytest pytest -q tests/test_acquisition_gov_loader.py
"""
import asyncio
import hashlib
import importlib.util
import json
import sqlite3
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    loaded = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(loaded)
    return loaded


loader = module("load_acquisition_gov", ROOT / "scripts/load_acquisition_gov.py")
fixture = module("fixture_recording", ROOT / "deploy/acquisition-gov/test/fixture_recording.py")
GSA = f"{fixture.UPLOADS}/GSA_RFO_Deviation_Part-10.pdf"
NASA = f"{fixture.UPLOADS}/NASA_RFO_Deviation_Part-10.pdf"


@pytest.fixture(scope="module")
def recording(tmp_path_factory):
    path = tmp_path_factory.mktemp("rec")
    fixture.write(path)
    return path


class Fetcher(loader.Fetcher):
    """The loader's own fetcher, with the package's _fetch_bytes answered from
    the recording as the site would: recorded errors raise, and overrides map a
    URL to an exception or to replacement bytes. Records what was requested."""

    def __init__(self, recording, overrides=None, **kwargs):
        super().__init__(retry_pause=0, log=lambda message: None, **kwargs)
        self.recording = loader.Recorder(recording)
        self.overrides = overrides or {}
        self.asked = []

    async def _fetch(self, url, kind):
        async def fetch_bytes(url, *, allowed_types, max_bytes):
            self.asked.append(url)
            override = self.overrides.get(url)
            if isinstance(override, Exception):
                raise override
            entry = self.recording.load(url, (allowed_types, max_bytes))
            if "error" in entry:
                raise RuntimeError(entry["error"])
            return (override if override is not None else entry["body"]), entry["content_type"], entry["final_url"]

        real, loader.server._fetch_bytes = loader.server._fetch_bytes, fetch_bytes
        try:
            return await super()._fetch(url, kind)
        finally:
            loader.server._fetch_bytes = real

    async def _download(self, url, kind, cached=None):
        # Fixture transport is offline; production conditional transport is
        # exercised separately below with real response status and headers.
        self.requests += 1
        body, content_type, final_url = await loader.server._fetch_bytes(url, allowed_types=kind[0], max_bytes=kind[1])
        self.downloads += 1
        self.bytes += len(body)
        return {'url': url, 'final_url': final_url, 'content_type': content_type,
                'body': body, 'sha256': hashlib.sha256(body).hexdigest(), 'fetched_at': loader.server._now()}


def run(db, fetcher, **options):
    return asyncio.run(loader.Loader(db, fetcher, log=lambda message: None, **options).run())


def rows(path, sql, *params):
    db = sqlite3.connect(path)
    try:
        return db.execute(sql, params).fetchall()
    finally:
        db.close()


def meta(path):
    return dict(rows(path, "SELECT key, value FROM meta"))


def test_first_load_then_reuse_and_cleanup(tmp_path, recording):
    path = tmp_path / "d1.sqlite"
    first = run(loader.LocalD1(path), Fetcher(recording))
    assert meta(path) == {"current": "1"}
    assert first["pdfs"] == 2 and first["fetch_errors"] == 51  # 51 parts are HTTP 404 in the fixture
    assert first["parsed"] == first["fetched"] - first["fetch_errors"] == 8
    assert rows(path, "SELECT COUNT(*) FROM sources WHERE snapshot = 1") == [(1 + 53 + 3 + 2,)]
    assert rows(path, "SELECT COUNT(*) FROM index_deviations") == [(4,)]
    # The GSA PDF is listed for parts 10 and 12 (and twice for 10); stored once.
    assert rows(path, "SELECT COUNT(DISTINCT url) FROM index_deviations") == [(2,)]

    second = run(loader.LocalD1(path), Fetcher(recording), full=True)
    assert (second["parsed"], second["reused"]) == (0, 8)
    assert meta(path) == {"current": "2", "previous": "1"}
    docs = rows(path, "SELECT COUNT(*) FROM docs")

    run(loader.LocalD1(path), Fetcher(recording), full=True)
    assert meta(path) == {"current": "3", "previous": "2"}
    assert rows(path, "SELECT DISTINCT snapshot FROM sources ORDER BY snapshot") == [(2,), (3,)]
    assert rows(path, "SELECT COUNT(*) FROM docs") == docs, "shared content is kept, not duplicated"


def test_incremental_run_carries_unchecked_pdfs_forward(tmp_path, recording):
    path = tmp_path / "d1.sqlite"
    run(loader.LocalD1(path), Fetcher(recording))
    before = dict(rows(path, "SELECT key, retrieved_at FROM sources WHERE snapshot = 1 AND key LIKE 'pdf:%'"))
    fetcher = Fetcher(recording)
    stats = run(loader.LocalD1(path), fetcher, revalidate=0)
    assert GSA not in fetcher.asked and NASA not in fetcher.asked
    assert stats["carried_forward"] == 2
    after = dict(rows(path, "SELECT key, retrieved_at FROM sources WHERE snapshot = 2 AND key LIKE 'pdf:%'"))
    assert after == before, "carried PDFs keep the fetch time of the copy they serve"

    fetcher = Fetcher(recording)
    stats = run(loader.LocalD1(path), fetcher, revalidate=1)
    assert fetcher.asked.count(GSA) + fetcher.asked.count(NASA) == 1, "only the least recently checked PDF"
    assert stats["carried_forward"] == 1


def test_transient_failure_keeps_the_last_good_copy(tmp_path, recording):
    path = tmp_path / "d1.sqlite"
    run(loader.LocalD1(path), Fetcher(recording))
    good = rows(path, "SELECT doc, error FROM sources WHERE snapshot = 1 AND key = ?", f"pdf:{NASA}")
    fetcher = Fetcher(recording, {NASA: RuntimeError("Acquisition.gov returned HTTP 503: busy")})
    stats = run(loader.LocalD1(path), fetcher, full=True)
    assert fetcher.asked.count(NASA) == 2, "a transient failure is retried once"
    assert stats["transient_kept"] == 1
    assert rows(path, "SELECT doc, error FROM sources WHERE snapshot = 2 AND key = ?", f"pdf:{NASA}") == good

    # A lasting failure (HTTP 404) replaces it: the live tool would report that error.
    run(loader.LocalD1(path), Fetcher(recording, {NASA: RuntimeError("Acquisition.gov returned HTTP 404: gone")}), full=True)
    assert rows(path, "SELECT doc, error FROM sources WHERE snapshot = 3 AND key = ?", f"pdf:{NASA}") == [(None, "Acquisition.gov returned HTTP 404: gone")]


def test_unusable_index_or_rate_limit_stops_without_switching(tmp_path, recording):
    path = tmp_path / "d1.sqlite"
    run(loader.LocalD1(path), Fetcher(recording))
    with pytest.raises(loader.Abort, match="Index unavailable"):
        run(loader.LocalD1(path), Fetcher(recording, {fixture.INDEX: RuntimeError("Acquisition.gov returned HTTP 500: x")}))
    shrunk = (fixture.FIXTURES / "rfo-index.html").read_bytes().replace(b"NASA_RFO_Deviation_Part-10.pdf", b"GSA_RFO_Deviation_Part-10.pdf")
    with pytest.raises(loader.Abort, match="deviation PDFs but the current snapshot has 2"):
        run(loader.LocalD1(path), Fetcher(recording, {fixture.INDEX: shrunk}), full=True)
    with pytest.raises(loader.Abort, match="rate limited"):
        run(loader.LocalD1(path), Fetcher(recording, {NASA: RuntimeError("Acquisition.gov rate limited the request (HTTP 429).")}), full=True)
    assert meta(path)["current"] == "1"
    assert rows(path, "SELECT COUNT(*) FROM sources WHERE snapshot = 1") == [(59,)]


def test_an_interrupted_run_resumes_its_staged_snapshot(tmp_path, recording):
    path = tmp_path / "d1.sqlite"
    run(loader.LocalD1(path), Fetcher(recording))
    with pytest.raises(loader.Abort):
        run(loader.LocalD1(path), Fetcher(recording, {NASA: RuntimeError("Acquisition.gov returned HTTP 403: blocked")}), full=True)
    assert meta(path) == {"current": "1", "staging": "2"}
    fetcher = Fetcher(recording)
    run(loader.LocalD1(path), fetcher, full=True)
    assert meta(path) == {"current": "2", "previous": "1"}
    assert GSA not in fetcher.asked, "a PDF the interrupted run staged is not fetched again"
    assert NASA in fetcher.asked


def test_statements_fit_d1_limits(tmp_path, recording):
    statements = []

    class Capture(loader.LocalD1):
        def execute(self, batch):
            statements.extend(batch)
            super().execute(batch)

    run(Capture(tmp_path / "d1.sqlite"), Fetcher(recording))
    assert any("INSERT OR REPLACE INTO pages" in s for s in statements)
    for statement in statements:
        assert len(statement.encode("utf-8")) < 100_000
    # The generated PDF's page over 200,000 characters is one long applicability line.
    assert rows(tmp_path / "d1.sqlite", "SELECT applicability, over_cap FROM pages WHERE page = 35 AND seq = 0") == [("[[0, 200000]]", 1)]


def test_split_text_counts_code_points_and_fits_statements():
    text = "a'\U0001F600" * 40_000
    pieces = loader.split_text(text)
    assert "".join(piece for _, _, piece in pieces) == text
    assert [start for start, _, _ in pieces] == [sum(length for _, length, _ in pieces[:i]) for i in range(len(pieces))]
    for _, _, piece in pieces:
        assert len(loader.quote(piece).encode("utf-8")) < loader.STATEMENT_BYTES
    assert loader.split_text("") == [(0, 0, "")]
    assert loader.quote("a\x00b'") == "('a' || char(0) || 'b''')"


def test_applicability_offsets_match_the_package():
    text = "Intro\r\n4. APPLICABILITY: all\nNot this\x0bThis applies to everyone end"
    found = loader.applicability(3, text)
    lines = [" ".join(text[a:b].split()) for a, b in found]
    expected = loader._pdf._extract_document_fields([(3, text)])["applicability_text"]
    assert "\n".join(f"Page 3: {line}" for line in lines) == expected


def test_parser_version_change_reparses_identical_sources_on_full_reload(tmp_path, recording, monkeypatch):
    """A patch parser must not reuse an old PDF's derived date matches."""
    path = tmp_path / "d1.sqlite"
    monkeypatch.setattr(loader, "PARSER_VERSION", "1.0.9+3")
    run(loader.LocalD1(path), Fetcher(recording), full=True)
    old = dict(rows(path, "SELECT key, doc FROM sources WHERE snapshot = 1 AND error IS NULL"))
    monkeypatch.setattr(loader, "PARSER_VERSION", "1.0.10+3")
    stats = run(loader.LocalD1(path), Fetcher(recording), full=True)
    new = dict(rows(path, "SELECT key, doc FROM sources WHERE snapshot = 2 AND error IS NULL"))
    assert old.keys() == new.keys()
    assert all(new[key] != old[key] for key in old)
    assert (stats["parsed"], stats["reused"], stats["carried_forward"]) == (8, 0, 0)


def test_parser_version_change_incremental_reload_retains_unchecked_pdf(tmp_path, recording, monkeypatch):
    """Document why release acceptance requires a full refresh, not the daily batch."""
    path = tmp_path / "d1.sqlite"
    monkeypatch.setattr(loader, "PARSER_VERSION", "1.0.9+3")
    run(loader.LocalD1(path), Fetcher(recording), full=True)
    old = dict(rows(path, "SELECT key, doc FROM sources WHERE snapshot = 1 AND key LIKE 'pdf:%'"))
    monkeypatch.setattr(loader, "PARSER_VERSION", "1.0.10+3")
    stats = run(loader.LocalD1(path), Fetcher(recording), revalidate=0)
    new = dict(rows(path, "SELECT key, doc FROM sources WHERE snapshot = 2 AND key LIKE 'pdf:%'"))
    assert new == old
    assert stats["carried_forward"] == 2


def test_new_parser_does_not_resume_old_staged_pdf(tmp_path, recording, monkeypatch):
    path = tmp_path / 'd1.sqlite'
    monkeypatch.setattr(loader, 'PARSER_VERSION', '1.0.10+3')
    run(loader.LocalD1(path), Fetcher(recording), full=True)
    with pytest.raises(loader.Abort):
        run(loader.LocalD1(path), Fetcher(recording, {NASA: RuntimeError('Acquisition.gov returned HTTP 403: blocked')}), full=True)
    old = rows(path, 'SELECT doc FROM sources WHERE snapshot = 2 AND key = ?', f'pdf:{GSA}')[0][0]
    assert meta(path) == {'current': '1', 'staging': '2'}
    monkeypatch.setattr(loader, 'PARSER_VERSION', '1.0.10+4')
    fetcher = Fetcher(recording)
    stats = run(loader.LocalD1(path), fetcher, full=True)
    assert GSA in fetcher.asked, 'old derived data must not pass the recent-stage done check'
    assert NASA in fetcher.asked
    assert meta(path) == {'current': '2', 'previous': '1'}
    new = rows(path, 'SELECT doc, content_sha256 FROM sources WHERE snapshot = 2 AND key = ?', f'pdf:{GSA}')[0]
    assert new[0] != old and new[0] == loader.doc_id('pdf', new[1])
    assert stats['carried_forward'] == 0


def test_staged_fetch_error_is_retried_on_resume(tmp_path, recording):
    path = tmp_path / 'd1.sqlite'
    run(loader.LocalD1(path), Fetcher(recording), full=True)
    db = loader.LocalD1(path)
    loader.Loader(db, Fetcher(recording), log=lambda _: None).setup()
    db.execute([f"INSERT OR REPLACE INTO sources SELECT 2,key,url,final_url,source_id,retrieved_at,content_sha256,'HTTP 404',NULL FROM sources WHERE snapshot=1 AND key={loader.quote('pdf:'+NASA)};"])
    fetcher = Fetcher(recording)
    run(db, fetcher, revalidate=0)
    assert NASA in fetcher.asked
    assert rows(path, 'SELECT error FROM sources WHERE snapshot=2 AND key=?', f'pdf:{NASA}') == [(None,)]


@pytest.fixture
def compact_parts(monkeypatch):
    # Only the two successful model pages from this saved fixture; no live site.
    monkeypatch.setattr(loader, 'PARTS', (10, 12))


def test_raw_cache_preserves_pdf_bytes_url_and_hash(tmp_path, recording, compact_parts):
    """The durable cache must survive a fresh process, including guidance PDFs."""
    path = tmp_path / 'd1.sqlite'
    cache_path = tmp_path / 'raw-cache'
    run(loader.LocalD1(path), Fetcher(recording, raw_cache=loader.Recorder(cache_path)))
    cache = loader.Recorder(cache_path)
    saved = loader.Recorder(recording)
    pdf_urls = [GSA, NASA, *[url for url in loader.constants.GUIDANCE_URLS.values() if url.endswith('.pdf')]]
    for url in pdf_urls:
        expected = saved.load(url, loader.PDF)
        actual = cache.load(url, loader.PDF)
        assert actual['url'] == url
        assert actual['body'] == expected['body']
        assert actual['sha256'] == hashlib.sha256(expected['body']).hexdigest()
    manifest = json.loads((cache_path / 'manifest.json').read_text())
    assert manifest[cache.key(GSA, loader.PDF)]['sha256'] == cache.load(GSA, loader.PDF)['sha256']
    assert (cache_path / 'bodies' / cache.load(GSA, loader.PDF)['sha256']).read_bytes() == cache.load(GSA, loader.PDF)['body']


def test_reparse_forces_extraction_without_network_or_mutating_live_docs(tmp_path, recording, monkeypatch, compact_parts):
    path = tmp_path / 'd1.sqlite'
    cache_path = tmp_path / 'raw-cache'
    run(loader.LocalD1(path), Fetcher(recording, raw_cache=loader.Recorder(cache_path)))
    original_sources = rows(path, 'SELECT key, doc FROM sources WHERE snapshot=1 AND error IS NULL ORDER BY key')
    original_pages = rows(path, 'SELECT * FROM pages ORDER BY doc,page,seq')
    parsed_kinds = []
    real_parse = loader.parse

    async def counted_parse(kind, body, **inputs):
        parsed_kinds.append(kind)
        return await real_parse(kind, body, **inputs)

    class Offline(loader.Fetcher):
        async def _fetch(self, *args, **kwargs):
            raise AssertionError('reparse attempted a network fetch')

        async def _download(self, *args, **kwargs):
            raise AssertionError('reparse attempted a download')

    monkeypatch.setattr(loader, 'parse', counted_parse)
    stats = run(loader.LocalD1(path), Offline(raw_cache=loader.Recorder(cache_path)), reparse=True)
    reparsed_sources = rows(path, 'SELECT key, doc FROM sources WHERE snapshot=2 AND error IS NULL ORDER BY key')
    assert [key for key, _ in reparsed_sources] == [key for key, _ in original_sources]
    assert all(old_doc != new_doc for (_, old_doc), (_, new_doc) in zip(original_sources, reparsed_sources))
    assert len(parsed_kinds) == 8 and 'pdf' in parsed_kinds and 'guidance_pdf' in parsed_kinds
    assert stats['requests'] == stats['downloads'] == 0
    assert rows(path, 'SELECT key, doc FROM sources WHERE snapshot=1 AND error IS NULL ORDER BY key') == original_sources
    old_docs = {doc for _, doc in original_sources}
    assert [row for row in rows(path, 'SELECT * FROM pages ORDER BY doc,page,seq') if row[0] in old_docs] == original_pages


@pytest.mark.parametrize('corrupt', [False, True], ids=['missing', 'corrupt'])
def test_reparse_bad_raw_cache_aborts_without_download_or_switch(tmp_path, recording, corrupt, compact_parts):
    path = tmp_path / 'd1.sqlite'
    cache_path = tmp_path / 'raw-cache'
    run(loader.LocalD1(path), Fetcher(recording, raw_cache=loader.Recorder(cache_path)))
    sha = loader.Recorder(cache_path).load(NASA, loader.PDF)['sha256']
    body_path = cache_path / 'bodies' / sha
    if corrupt:
        body_path.write_bytes(b'broken PDF')
    else:
        body_path.unlink()

    class Offline(loader.Fetcher):
        async def _fetch(self, *args, **kwargs):
            raise AssertionError('missing or corrupt cache must never fall back to network')

    with pytest.raises(loader.Abort):
        run(loader.LocalD1(path), Offline(raw_cache=loader.Recorder(cache_path)), reparse=True)
    assert meta(path)['current'] == '1'


def test_conditional_pdf_reload_downloads_only_new_or_changed_and_keeps_pacing(tmp_path, monkeypatch):
    """Real fetch logic and pacer, with a fake pooled httpx origin and clock instead of waits."""
    from contextlib import asynccontextmanager
    new_url = f'{fixture.UPLOADS}/NEW_RFO_Deviation_Part-10.pdf'
    html_url = f'{loader.constants.RFO_INDEX_URL}/far-overhaul-part-10'
    bodies = {GSA: fixture.pdf([['Original GSA']]), NASA: fixture.pdf([['Original NASA']]),
              html_url: b'<html><body><h1>Part 10</h1></body></html>'}
    versions = {GSA: 'gsa-1', NASA: 'nasa-1', html_url: 'part10-1'}
    now = [1_800_000_000.0]
    requests = []

    async def sleep(seconds):
        now[0] += seconds

    pacer = loader.server.FederalApiPacer(
        bucket='www.acquisition.gov', default_interval=3.0,
        environment={'FEDERAL_API_MIN_INTERVAL_SECONDS': '3'},
        pacing_dir=tmp_path / 'pacing', clock=lambda: now[0], sleep=sleep,
    )
    monkeypatch.setattr(loader.server, '_pacer', pacer)

    class FakeClient:
        @asynccontextmanager
        async def stream(self, method, url, headers=None):
            hdrs = dict(headers or {})
            requests.append((url, now[0], hdrs))
            etag = f'"{versions[url]}"'
            response_headers = {'etag': etag, 'last-modified': 'Wed, 01 Oct 2025 12:00:00 GMT'}
            if hdrs.get('If-None-Match') == etag:
                yield loader.httpx.Response(304, headers=response_headers, content=b'')
                return
            response_headers['content-type'] = 'text/html' if url == html_url else 'application/pdf'
            yield loader.httpx.Response(200, headers=response_headers, content=bodies[url])

    monkeypatch.setattr(loader.server, '_get_client', lambda: FakeClient())
    cache_path = tmp_path / 'raw-cache'

    async def reload(items):
        fetcher = loader.Fetcher(raw_cache=loader.Recorder(cache_path), retry_pause=0, log=lambda _: None)
        results = {url: await fetcher.fetch(url, kind) for url, kind in items}
        return fetcher, results

    first, _ = asyncio.run(reload([(GSA, loader.PDF), (NASA, loader.PDF), (html_url, loader.HTML)]))
    assert (first.downloads, first.checks) == (3, 0)
    unchanged, _ = asyncio.run(reload([(GSA, loader.PDF), (NASA, loader.PDF), (html_url, loader.HTML)]))
    assert (unchanged.downloads, unchanged.checks, unchanged.bytes) == (0, 3, 0)
    bodies[NASA] = fixture.pdf([['Changed NASA']])
    versions[NASA] = 'nasa-2'
    bodies[new_url] = fixture.pdf([['New agency']])
    versions[new_url] = 'new-1'
    changed, results = asyncio.run(reload([(GSA, loader.PDF), (NASA, loader.PDF), (new_url, loader.PDF)]))
    assert (changed.downloads, changed.checks) == (2, 1)
    assert results[NASA]['body'] == bodies[NASA]
    assert results[new_url]['body'] == bodies[new_url]
    assert results[NASA]['sha256'] == hashlib.sha256(bodies[NASA]).hexdigest()
    assert all(later[1] - earlier[1] >= 3 for earlier, later in zip(requests, requests[1:]))
    assert requests[3][2] == {'If-None-Match': '"gsa-1"', 'If-Modified-Since': 'Wed, 01 Oct 2025 12:00:00 GMT'}
    assert requests[5][2] == {'If-None-Match': '"part10-1"', 'If-Modified-Since': 'Wed, 01 Oct 2025 12:00:00 GMT'}
    assert requests[-1][2] == {}, 'a new URL must not inherit another PDF’s validators'


def test_conditional_download_falls_back_to_curl_on_httpx_error(tmp_path, monkeypatch):
    from contextlib import asynccontextmanager
    body = fixture.pdf([['Curl fallback']])
    now = [1_800_000_000.0]

    async def sleep(seconds):
        now[0] += seconds

    pacer = loader.server.FederalApiPacer(
        bucket='www.acquisition.gov', default_interval=3.0,
        environment={'FEDERAL_API_MIN_INTERVAL_SECONDS': '3'},
        pacing_dir=tmp_path / 'pacing', clock=lambda: now[0], sleep=sleep,
    )
    monkeypatch.setattr(loader.server, '_pacer', pacer)
    monkeypatch.setattr(loader.shutil, 'which', lambda executable: '/fixture/curl')

    class BrokenClient:
        @asynccontextmanager
        async def stream(self, method, url, headers=None):
            raise loader.httpx.ConnectError('simulated TLS error')
            yield  # pragma: no cover

    curl_calls = []

    async def fake_curl(url, *, max_bytes, headers):
        curl_calls.append(url)
        return loader.httpx.Response(200, headers={'content-type': 'application/pdf', 'etag': '"c1"'}, content=body), body

    monkeypatch.setattr(loader.server, '_get_client', lambda: BrokenClient())
    monkeypatch.setattr(loader, '_conditional_curl_once', fake_curl)
    fetcher = loader.Fetcher(raw_cache=loader.Recorder(tmp_path / 'raw-cache'), retry_pause=0, log=lambda _: None)
    result = asyncio.run(fetcher.fetch(GSA, loader.PDF))
    assert curl_calls == [GSA]
    assert result['body'] == body


def test_parse_pdf_opens_pdf_reader_once_for_multipage_pdf(monkeypatch):
    body = fixture.pdf([['Page one'], ['Page two'], ['Page three'], ['Page four'], ['Page five']])
    opens = 0
    real_reader = loader._pdf.PdfReader

    def counted_reader(*args, **kwargs):
        nonlocal opens
        opens += 1
        return real_reader(*args, **kwargs)

    monkeypatch.setattr(loader._pdf, 'PdfReader', counted_reader)
    parsed = loader.parse_pdf(body)
    assert opens == 1
    assert parsed['info']['total_pages'] == 5
    assert [p['text'] for p in parsed['pages']] == ['Page one', 'Page two', 'Page three', 'Page four', 'Page five']


def test_guidance_pdf_extracts_beyond_25_pages():
    body = fixture.pdf([[f'Guidance page {i}'] for i in range(1, 28)])
    parsed = loader.parse_guidance_pdf(body)
    assert parsed['info']['total_pages'] == 27
    assert parsed['info']['status'] == 'complete'
    assert '[Page 27]\nGuidance page 27' in parsed['streams']['text']


def test_parse_timeout_treated_as_transient_and_keeps_prior_good_copy(tmp_path, recording, monkeypatch, compact_parts):
    path = tmp_path / 'd1.sqlite'
    run(loader.LocalD1(path), Fetcher(recording))
    good = rows(path, 'SELECT doc, error FROM sources WHERE snapshot = 1 AND key = ?', f'pdf:{NASA}')
    real_parse = loader.parse

    async def timeout_nasa(kind, body, **arguments):
        if kind == 'pdf' and arguments.get('source_url') == NASA:
            raise loader.ParseTimeoutError('pdf parsing exceeded its 300-second time budget.')
        return await real_parse(kind, body, **arguments)

    monkeypatch.setattr(loader, 'parse', timeout_nasa)
    monkeypatch.setattr(loader, 'PARSER_VERSION', loader.PARSER_VERSION + '+timeout-test')
    stats = run(loader.LocalD1(path), Fetcher(recording), full=True)
    assert stats['parse_timeouts'] == 1
    assert stats['parse_errors'] == 1
    assert stats['transient_kept'] == 1
    assert rows(path, 'SELECT doc, error FROM sources WHERE snapshot = 2 AND key = ?', f'pdf:{NASA}') == good


def test_part_parse_error_threshold_aborts_before_switch(tmp_path, recording, monkeypatch, compact_parts):
    path = tmp_path / 'd1.sqlite'
    run(loader.LocalD1(path), Fetcher(recording))
    real_parse = loader.parse

    async def broken_parts(kind, body, **arguments):
        if kind == 'html' and arguments.get('part') is not None:
            return {'kind': 'html', 'info': {'error': 'DOM changed'}}
        return await real_parse(kind, body, **arguments)

    monkeypatch.setattr(loader, 'parse', broken_parts)
    monkeypatch.setattr(loader, 'PARSER_VERSION', loader.PARSER_VERSION + '+dom-drift')
    with pytest.raises(loader.Abort, match='part pages failed to fetch or parse'):
        run(loader.LocalD1(path), Fetcher(recording), full=True)
    assert meta(path)['current'] == '1'


@pytest.mark.parametrize('transient_error', [False, True], ids=['unposted-404', 'incomplete-503'])
def test_reparse_preserves_unposted_resources_but_aborts_on_transient_cache(tmp_path, recording, monkeypatch, transient_error):
    """Unposted FAR parts have truthful error rows and no PDF/body to extract."""
    monkeypatch.setattr(loader, 'PARTS', (10, 12, 20, 21))
    path = tmp_path / 'd1.sqlite'
    cache_path = tmp_path / 'raw-cache'
    run(loader.LocalD1(path), Fetcher(recording, raw_cache=loader.Recorder(cache_path)))
    unposted = rows(path, "SELECT key,error,doc FROM sources WHERE snapshot=1 AND key IN ('part:20','part:21') ORDER BY key")
    assert len(unposted) == 2 and all('HTTP 404' in error and doc is None for _, error, doc in unposted)
    cache = loader.Recorder(cache_path)
    if transient_error:
        url = f'{loader.constants.RFO_INDEX_URL}/far-overhaul-part-20'
        cache.save(url, loader.HTML, {'url': url, 'error': 'Acquisition.gov returned HTTP 503: busy',
                                    'transient': True, 'fetched_at': loader.server._now()})

    class Offline(loader.Fetcher):
        async def _fetch(self, *args, **kwargs):
            raise AssertionError('offline cached error attempted a fetch')

    if transient_error:
        with pytest.raises(loader.Abort, match='no complete raw cached copy'):
            run(loader.LocalD1(path), Offline(raw_cache=cache), reparse=True)
        assert meta(path)['current'] == '1'
    else:
        stats = run(loader.LocalD1(path), Offline(raw_cache=cache), reparse=True)
        assert stats['requests'] == stats['downloads'] == 0
        assert stats['fetch_errors'] == 2 and stats['parsed'] == 8
        assert rows(path, "SELECT key,error,doc FROM sources WHERE snapshot=2 AND key IN ('part:20','part:21') ORDER BY key") == unposted


@pytest.mark.asyncio
async def test_acq1_loader_download_accepts_gzip_content_encoding(monkeypatch, tmp_path):
    """ACQ-1: Fetcher._download() accepts gzip Content-Encoding returned by server._get_client()."""
    import gzip
    import httpx

    payload = b"<html><body><h1>FAR Part 10</h1></body></html>"
    compressed = gzip.compress(payload)
    transport = httpx.MockTransport(
        lambda req: httpx.Response(
            200,
            headers={"Content-Type": "text/html", "Content-Encoding": "gzip"},
            content=compressed,
        )
    )
    client = httpx.AsyncClient(transport=transport, follow_redirects=False)

    class NoWait:
        from contextlib import asynccontextmanager
        @asynccontextmanager
        async def request_slot(self):
            class Slot:
                def observe_response(self, r): pass
                def raise_if_rate_limited(self, r, **kw): pass
            yield Slot()

    monkeypatch.setattr(loader.server, "_client", client)
    monkeypatch.setattr(loader.server, "_pacer", NoWait())
    try:
        recorder = loader.Recorder(tmp_path / "raw")
        f = loader.Fetcher(raw_cache=recorder)
        res = await f._download("https://www.acquisition.gov/far-overhaul/far-part-deviation-guide/far-overhaul-part-10", loader.HTML)
        assert res["body"] == payload
    finally:
        await client.aclose()


def test_acq2_agency_table_matches_whole_word_and_mixed_case_acronyms():
    """ACQ-2: agency_table() aligns with server._matching_agency_names() on DoD/DoE and whole words."""
    parts = [{
        "part": 10,
        "agency_deviations": [
            {"agency": "Department of Defense (DoD)"},
            {"agency": "DoD"},
            {"agency": "Department of Energy (DoE)"},
            {"agency": "Department of State"},
            {"agency": "United States Treasury"},
        ],
    }]
    table = loader.agency_table(parts)
    by_name = {name: (norm, acr) for name, norm, acr in table}
    assert by_name["Department of Defense (DoD)"][1] == "DOD"
    assert by_name["DoD"][1] == "DOD"
    assert by_name["Department of Energy (DoE)"][1] == "DOE"


def test_acq3_fatal_and_transient_match_unified_server_messages():
    """ACQ-3: fatal() and transient() recognize current server.py error wording."""
    assert loader.fatal("The government's Acquisition.gov API is limiting requests right now. This is on the government's side. Try again in about 2 minutes.")
    assert loader.transient("The government's Acquisition.gov API isn't responding right now (error 503). This is on the government's side; try again in a few minutes.")
    assert loader.transient("The government's Acquisition.gov API isn't responding right now (timed out). This is on the government's side; try again in a few minutes.")


def test_acq4_extract_pdf_pages_once_preserves_text_on_outlined_check_exception(monkeypatch):
    """ACQ-4: non-TypeError exceptions in _has_outlined_text() do not wipe readable page text."""
    from pypdf import PdfWriter
    import io

    # Minimal valid PDF with readable text
    pdf_bytes = (Path(__file__).resolve().parents[1] / "servers/acquisition-gov-mcp/tests/fixtures").exists()
    from acquisition_gov_mcp import _pdf as acq_pdf
    # Build a 1-page PDF using reportlab/minimal raw PDF bytes with "Hello FAR"
    raw_pdf = (
        b"%PDF-1.4\n"
        b"1 0 obj<</Type/Catalog/Pages 2 0 R>>endobj\n"
        b"2 0 obj<</Type/Pages/Kids[3 0 R]/Count 1>>endobj\n"
        b"3 0 obj<</Type/Page/Parent 2 0 R/MediaBox[0 0 612 792]/Resources<</Font<</F1 4 0 R>>>>/Contents 5 0 R>>endobj\n"
        b"4 0 obj<</Type/Font/Subtype/Type1/BaseFont/Helvetica>>endobj\n"
        b"5 0 obj<</Length 44>>stream\nBT /F1 12 Tf 72 720 Td (Hello FAR text) Tj ET\nendstream endobj\n"
        b"xref\n0 6\n0000000000 65535 f \n0000000009 00000 n \n0000000056 00000 n \n0000000111 00000 n \n0000000238 00000 n \n0000000306 00000 n \n"
        b"trailer<</Size 6/Root 1 0 R>>\nstartxref\n399\n%%EOF\n"
    )
    monkeypatch.setattr(acq_pdf, "_has_outlined_text", lambda *a, **kw: (_ for _ in ()).throw(KeyError("bad font")))
    pages, failure = loader._extract_pdf_pages_once(raw_pdf)
    assert failure is None
    assert len(pages) == 1
    assert "Hello FAR text" in pages[0][1]
    assert any("outlined-text check failed: KeyError" in w for w in pages[0][2])


def test_acq5_parse_html_verifies_guidance_resource_identity():
    """ACQ-5: parse_html(resource='faq') rejects WAF/error pages lacking guidance headings."""
    waf_html = b"<html><body><main><h1>Access Denied</h1><p>Blocked by WAF.</p></main></body></html>"
    res = loader.parse_html(waf_html, part=None, resource="faq")
    assert "error" in res["info"]
    assert "could not be verified" in res["info"]["error"]

    good_html = b"<html><body><main><h1>FAR Overhaul Frequently Asked Questions</h1><p>Answer text.</p></main></body></html>"
    ok = loader.parse_html(good_html, part=None, resource="faq")
    assert ok["info"].get("error") is None


def test_parser_version_follows_parsing_code_not_package_version():
    """A server- or Worker-only release must not re-parse every stored PDF."""
    assert loader.PARSER_VERSION == f"{loader.FORMAT}:{loader.PARSER_DIGEST}"
    assert loader.__version__ not in loader.PARSER_VERSION
    assert loader.parser_matches(loader.PARSER_VERSION)
    assert not loader.parser_matches("")
    assert not loader.parser_matches("1.0.19+5")



def test_pinned_digest_line_does_not_change_the_digest(monkeypatch):
    assert loader._parser_digest() == loader.PARSER_DIGEST


def test_passing_fetch_failure_keeps_the_last_good_part_and_pdf(tmp_path, recording):
    """2026-12-19: a 503 on a part page, or an HTML page served for a PDF, replaced the good copy with an error."""
    path = tmp_path / "d1.sqlite"
    run(loader.LocalD1(path), Fetcher(recording))
    good = rows(path, "SELECT key FROM sources WHERE snapshot=1 AND key LIKE 'part:%' AND error IS NULL AND doc IS NOT NULL")
    key = good[0][0]
    url = f"{loader.constants.RFO_INDEX_URL}/far-overhaul-part-{int(key.split(':')[1])}"
    stats = run(loader.LocalD1(path), Fetcher(recording, {
        url: RuntimeError("Acquisition.gov returned HTTP 503: busy"),
        NASA: RuntimeError("Unexpected Content-Type 'text/html' from Acquisition.gov."),
    }), full=True)
    cur = int(meta(path)["current"])
    part = rows(path, "SELECT error, doc IS NOT NULL FROM sources WHERE snapshot=? AND key=?", cur, key)
    pdf = rows(path, "SELECT error, doc IS NOT NULL FROM sources WHERE snapshot=? AND key=?", cur, f"pdf:{NASA}")
    assert [tuple(r) for r in part] == [(None, 1)]
    assert [tuple(r) for r in pdf] == [(None, 1)]
    assert stats["fetch_errors"] >= 1
