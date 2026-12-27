# SPDX-License-Identifier: MIT
"""Read-only MCP server for official FAR Overhaul resources on Acquisition.gov."""

from __future__ import annotations

import asyncio
from collections import OrderedDict
import hashlib
import re
import shutil
import json
import sys
import tempfile
import time
import zlib
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urljoin, urlsplit, urlunsplit

import httpx
from mcp.server import MCPServer

from ._errors import GovernmentApiError, UserInputError, plain_warnings, translate_error
from ._html import (
    _source_id, _validated_url, _validate_html_body, _main_content, _text_lines, _validate_heading, _section_number, _section_alternate, _validate_chunk_inputs, _extract_section, _chunk, _part_from_card, _agency_name, _parse_index, _parse_html_document
)
from ._pdf import _normalize_date, _labeled_date, _extract_document_fields, _read_pdf
from . import __version__, _html, _tool_errors
from ._throughput import AcquisitionGovPacer
from ._pacing import (
    FederalApiPacer,
    government_limited_message,
    government_unavailable_message,
)
from .constants import (
    ALLOWED_HOSTS,
    BASE_URL,
    DEFAULT_MAX_CHARACTERS,
    DEFAULT_TIMEOUT,
    GUIDANCE_URLS,
    MAX_HTML_BYTES,
    MAX_HTML_WORKER_BYTES,
    MAX_OUTPUT_CHARACTERS,
    MAX_PDF_BYTES,
    MAX_PDF_PAGES,
    MAX_PDF_PARSE_SECONDS,
    MAX_PDF_WORKER_BYTES,
    MAX_REDIRECTS,
    RFO_INDEX_URL,
    USER_AGENT,
)

mcp = MCPServer("acquisition-gov", version=__version__)
_client: httpx.AsyncClient | None = None
_prefer_system_curl = False
_prefer_system_curl_until = 0.0
_CURL_FALLBACK_COOLDOWN_SECONDS = 300.0
# Share the memory budget: never run a PDF and HTML parser child together.
_pdf_slots = asyncio.Semaphore(1)
_html_slots = _pdf_slots
NO_EFFECTIVE_DATE = ("effective_date: date not stated in the pages read; "
                     "check the official PDF before relying on an effective date.")
MAX_HTML_PARSE_SECONDS = 40
CACHE_TTL_SECONDS = 300.0


class _TTLCache:
    """Bounded in-memory LRU cache with monotonic TTL."""

    def __init__(self, *, max_entries: int, max_bytes: int | None = None, ttl: float = CACHE_TTL_SECONDS):
        self._max_entries = max_entries
        self._max_bytes = max_bytes
        self._ttl = ttl
        self._entries: OrderedDict[str, tuple[float, int, Any]] = OrderedDict()
        self._total_bytes = 0

    def get(self, key: str) -> Any | None:
        item = self._entries.get(key)
        if item is None:
            return None
        expires_at, size, value = item
        if time.monotonic() >= expires_at:
            self._entries.pop(key, None)
            self._total_bytes -= size
            return None
        self._entries.move_to_end(key)
        return value

    def set(self, key: str, value: Any, *, size: int = 0) -> None:
        if self._max_bytes is not None and size > self._max_bytes:
            return
        old = self._entries.pop(key, None)
        if old is not None:
            self._total_bytes -= old[1]
        self._entries[key] = (time.monotonic() + self._ttl, size, value)
        self._total_bytes += size
        while len(self._entries) > self._max_entries or (
            self._max_bytes is not None and self._total_bytes > self._max_bytes
        ):
            _, (_, evicted_size, _) = self._entries.popitem(last=False)
            self._total_bytes -= evicted_size

    def clear(self) -> None:
        self._entries.clear()
        self._total_bytes = 0


_index_cache = _TTLCache(max_entries=1)
_html_cache = _TTLCache(max_entries=16, max_bytes=20 * 1024 * 1024)
_pdf_cache = _TTLCache(max_entries=8, max_bytes=50 * 1024 * 1024)


def clear_caches() -> None:
    """Clear all in-memory TTL caches (index, HTML documents, and PDF bytes)."""
    _index_cache.clear()
    _html_cache.clear()
    _pdf_cache.clear()

async def _bounded_pacing_sleep(seconds: float) -> None:
    # Preserve the provider's full persisted cooldown, but do not occupy a tool
    # for minutes/days. This bounds waiting, not the provider's retry deadline.
    if seconds > 30:
        # No upstream request is sent while the government's cooldown is active.
        raise GovernmentApiError(government_limited_message(_SERVICE, seconds))
    await asyncio.sleep(seconds)


_SERVICE = "Acquisition.gov"


def _unavailable(reason: str) -> GovernmentApiError:
    return GovernmentApiError(government_unavailable_message(_SERVICE, reason))


# Up to three Acquisition.gov calls in flight; starts stay 3 seconds apart.
_pacer = AcquisitionGovPacer(sleep=_bounded_pacing_sleep)
_PART_RE = re.compile(r"(?:FAR\s*)?Part\s*[-:]?\s*(\d{1,2})", re.I)
_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_PAGE_MISSING_RE = re.compile(r"Acquisition\.gov returned HTTP (?:404|410)\b")
_REDIRECTS = {301, 302, 303, 307, 308}


def _now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _validate_part(part: int | str) -> int:
    try:
        value = int(str(part).strip())
    except (TypeError, ValueError) as exc:
        raise UserInputError(f"part must be an integer from 1 through 53. Got {part!r}.") from exc
    if not 1 <= value <= 53:
        raise UserInputError(f"part must be from 1 through 53. Got {value}.")
    return value


def _validate_date(value: str | None, field: str) -> str | None:
    if value is None:
        return None
    if not _ISO_DATE_RE.fullmatch(value.strip()):
        raise UserInputError(f"{field} must use YYYY-MM-DD format. Got {value!r}.")
    try:
        date.fromisoformat(value.strip())
    except ValueError as exc:
        raise UserInputError(
            f"{field}={value!r} isn't a real calendar date. "
            "Check the month and day (YYYY-MM-DD, e.g. '2026-04-16')."
        ) from exc
    return value.strip()


def _get_client() -> httpx.AsyncClient:
    global _client
    if _client is None:
        _client = httpx.AsyncClient(
            timeout=DEFAULT_TIMEOUT,
            follow_redirects=False,
            headers={"User-Agent": USER_AGENT, "Accept": "text/html,application/pdf", "Accept-Encoding": "gzip, identity"},
        )
    return _client


def _bounded_gunzip(data: bytes, *, max_bytes: int) -> bytes:
    """Decompress gzip bytes with a strict output cap to prevent zip bombs."""
    decompressor = zlib.decompressobj(16 + zlib.MAX_WBITS)
    try:
        out = decompressor.decompress(data, max_bytes + 1)
        if len(out) > max_bytes or decompressor.unconsumed_tail:
            raise GovernmentApiError(f"Acquisition.gov content exceeds the {max_bytes}-byte limit.")
        tail = decompressor.flush(max_bytes - len(out) + 1)
    except zlib.error as exc:
        raise GovernmentApiError("Acquisition.gov returned an invalid gzip response.") from exc
    total = len(out) + len(tail)
    if total > max_bytes:
        raise GovernmentApiError(f"Acquisition.gov content exceeds the {max_bytes}-byte limit.")
    if not decompressor.eof:
        raise GovernmentApiError("Acquisition.gov returned an invalid gzip response.")
    return out + tail


def _validate_response_headers(
    response: httpx.Response,
    *,
    current: str,
    redirect_count: int,
    allowed_types: tuple[str, ...],
    max_bytes: int,
) -> tuple[str | None, str]:
    """Validate status, redirects, content-type, encoding, and content-length before reading body."""
    if response.status_code in _REDIRECTS:
        location = response.headers.get("location")
        if not location:
            raise GovernmentApiError("Acquisition.gov returned a redirect without Location.")
        if redirect_count >= MAX_REDIRECTS:
            raise GovernmentApiError("Acquisition.gov exceeded the redirect limit.")
        try:
            return _validated_url(urljoin(current, location)), ""
        except ValueError as exc:
            raise GovernmentApiError(str(exc)) from exc
    if not 200 <= response.status_code < 300:
        # Never echo the response body.
        if response.status_code >= 500:
            raise _unavailable(f"error {response.status_code}")
        raise GovernmentApiError(
            f"Acquisition.gov returned HTTP {response.status_code} for this page."
        )
    encoding = response.headers.get("content-encoding", "identity").strip().lower()
    if encoding not in ("", "identity", "gzip"):
        raise GovernmentApiError(
            "Unexpected compressed Acquisition.gov response; only identity or gzip encoding is supported."
        )
    content_type = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if content_type not in allowed_types:
        raise GovernmentApiError(
            f"Unexpected Content-Type {content_type!r} from Acquisition.gov."
        )
    length = response.headers.get("content-length")
    if encoding != "gzip" and length and length.isdigit() and int(length) > max_bytes:
        raise GovernmentApiError(
            f"Acquisition.gov content exceeds the {max_bytes}-byte limit."
        )
    return None, content_type


async def _fetch_bytes(
    url: str,
    *,
    allowed_types: tuple[str, ...],
    max_bytes: int,
) -> tuple[bytes, str, str]:
    global _prefer_system_curl, _prefer_system_curl_until
    current = _validated_url(url)
    for redirect_count in range(MAX_REDIRECTS + 1):
        try:
            async with _pacer.request_slot() as pacing:
                use_curl = _prefer_system_curl
                if use_curl and _prefer_system_curl_until and time.monotonic() >= _prefer_system_curl_until:
                    _prefer_system_curl = False
                    _prefer_system_curl_until = 0.0
                    use_curl = False
                if use_curl and shutil.which("curl"):
                    response, response_body = await _curl_once(current, max_bytes=max_bytes)
                    pacing.observe_response(response)
                    pacing.raise_if_rate_limited(
                        response, service=_SERVICE, error_type=GovernmentApiError
                    )
                    redirect_target, content_type = _validate_response_headers(
                        response,
                        current=current,
                        redirect_count=redirect_count,
                        allowed_types=allowed_types,
                        max_bytes=max_bytes,
                    )
                    if redirect_target is not None:
                        current = redirect_target
                        continue
                    encoding = response.headers.get("content-encoding", "identity").strip().lower()
                    if encoding == "gzip":
                        response_body = _bounded_gunzip(response_body, max_bytes=max_bytes)
                    return response_body, content_type, current
                try:
                    async with _get_client().stream("GET", current) as streamed:
                        pacing.observe_response(streamed)
                        pacing.raise_if_rate_limited(
                            streamed, service=_SERVICE, error_type=GovernmentApiError
                        )
                        redirect_target, content_type = _validate_response_headers(
                            streamed,
                            current=current,
                            redirect_count=redirect_count,
                            allowed_types=allowed_types,
                            max_bytes=max_bytes,
                        )
                        if redirect_target is not None:
                            current = redirect_target
                            continue
                        response_body = await _bounded_httpx_body(
                            streamed, max_bytes=max_bytes
                        )
                        return response_body, content_type, current
                except httpx.RequestError:
                    if not shutil.which("curl"):
                        raise
                    # Acquisition.gov's CDN has intermittently stalled Python/OpenSSL
                    # clients while serving the same allowlisted URL to system curl.
                    # Use a temporary 5-minute cooldown before retrying pooled httpx.
                    _prefer_system_curl = True
                    _prefer_system_curl_until = time.monotonic() + _CURL_FALLBACK_COOLDOWN_SECONDS
                    response, response_body = await _curl_once(
                        current, max_bytes=max_bytes
                    )
                    pacing.observe_response(response)
                    pacing.raise_if_rate_limited(
                        response, service=_SERVICE, error_type=GovernmentApiError
                    )
                    redirect_target, content_type = _validate_response_headers(
                        response,
                        current=current,
                        redirect_count=redirect_count,
                        allowed_types=allowed_types,
                        max_bytes=max_bytes,
                    )
                    if redirect_target is not None:
                        current = redirect_target
                        continue
                    encoding = response.headers.get("content-encoding", "identity").strip().lower()
                    if encoding == "gzip":
                        response_body = _bounded_gunzip(response_body, max_bytes=max_bytes)
                    return response_body, content_type, current
        except httpx.TimeoutException as exc:
            raise _unavailable("timed out") from exc
        except httpx.RequestError as exc:
            raise _unavailable("could not connect") from exc
    raise GovernmentApiError("Acquisition.gov exceeded the redirect limit.")


async def _bounded_httpx_body(
    response: httpx.Response, *, max_bytes: int
) -> bytes:
    encoding = response.headers.get("content-encoding", "identity").strip().lower()
    if encoding not in ("", "identity", "gzip"):
        raise GovernmentApiError(
            "Unexpected compressed Acquisition.gov response; only identity or gzip encoding is supported."
        )
    length = response.headers.get("content-length")
    if encoding != "gzip" and length and length.isdigit() and int(length) > max_bytes:
        raise GovernmentApiError(f"Acquisition.gov content exceeds the {max_bytes}-byte limit.")
    chunks: list[bytes] = []
    size = 0
    if encoding == "gzip":
        if response.is_stream_consumed:
            data = response.content
            if len(data) > max_bytes:
                raise GovernmentApiError(f"Acquisition.gov content exceeds the {max_bytes}-byte limit.")
            return data
        decompressor = zlib.decompressobj(16 + zlib.MAX_WBITS)
        async for chunk in response.aiter_raw():
            if not chunk:
                continue
            try:
                out = decompressor.decompress(chunk, max_bytes - size + 1)
            except zlib.error as exc:
                raise GovernmentApiError("Acquisition.gov returned an invalid gzip response.") from exc
            size += len(out)
            if size > max_bytes or decompressor.unconsumed_tail:
                raise GovernmentApiError(f"Acquisition.gov content exceeds the {max_bytes}-byte limit.")
            if out:
                chunks.append(out)
        try:
            tail = decompressor.flush(max_bytes - size + 1)
        except zlib.error as exc:
            raise GovernmentApiError("Acquisition.gov returned an invalid gzip response.") from exc
        size += len(tail)
        if size > max_bytes:
            raise GovernmentApiError(f"Acquisition.gov content exceeds the {max_bytes}-byte limit.")
        if not decompressor.eof:
            raise GovernmentApiError("Acquisition.gov returned an invalid gzip response.")
        if tail:
            chunks.append(tail)
        return b"".join(chunks)
    async for chunk in response.aiter_bytes():
        size += len(chunk)
        if size > max_bytes:
            raise GovernmentApiError(f"Acquisition.gov content exceeds the {max_bytes}-byte limit.")
        chunks.append(chunk)
    return b"".join(chunks)


_CURL_TIMEOUT = 28
_CURL_FILESIZE_EXCEEDED = 63


async def _curl_once(url: str, *, max_bytes: int) -> tuple[httpx.Response, bytes]:
    """One HTTPS fetch, with a streaming body bound independent of curl version."""
    url = _validated_url(url)
    executable = shutil.which("curl")
    if not executable:
        raise GovernmentApiError("System curl fallback is unavailable.")
    with tempfile.TemporaryDirectory(prefix="acquisition-gov-mcp-") as temporary:
        headers_path = Path(temporary) / "headers"
        process = await asyncio.create_subprocess_exec(
            executable, "--disable", "--silent", "--show-error", "--proto", "=https",
            "--max-time", str(int(DEFAULT_TIMEOUT)), "--max-filesize", str(max_bytes),
            "--max-redirs", "0", "--header", f"User-Agent: {USER_AGENT}",
            "--header", "Accept: text/html,application/pdf", "--header", "Accept-Encoding: gzip, identity",
            "--dump-header", str(headers_path), "--output", "-",
            "--write-out", "%{stderr}\nSTATUS:%{http_code}\nTYPE:%{content_type}\nREDIRECT:%{redirect_url}\n", url,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        async def bounded_read(stream, limit):
            chunks = []
            size = 0
            while chunk := await stream.read(65536):
                size += len(chunk)
                if size > limit:
                    raise GovernmentApiError(f"Acquisition.gov curl response exceeds the {limit}-byte limit.")
                chunks.append(chunk)
            return b"".join(chunks)
        tasks = [asyncio.create_task(bounded_read(process.stdout, max_bytes)),
                 asyncio.create_task(bounded_read(process.stderr, 8192)),
                 asyncio.create_task(process.wait())]
        try:
            try:
                body, errors, _ = await asyncio.wait_for(asyncio.gather(*tasks), DEFAULT_TIMEOUT + 2)
            except asyncio.TimeoutError as exc:
                raise _unavailable("timed out") from exc
            if process.returncode:
                # Never pass curl's exit code or stderr to the user.
                if process.returncode == _CURL_TIMEOUT:
                    raise _unavailable("timed out")
                if process.returncode == _CURL_FILESIZE_EXCEEDED:
                    raise GovernmentApiError(f"Acquisition.gov content exceeds the {max_bytes}-byte limit.")
                raise _unavailable("could not connect")
            metadata = dict(line.split(":", 1) for line in errors.decode("utf-8", "replace").splitlines() if ":" in line)
            if not {"STATUS", "TYPE", "REDIRECT"}.issubset(metadata):
                raise GovernmentApiError("System curl returned incomplete response metadata.")
            status = int(metadata["STATUS"])
            raw_headers = headers_path.read_text(encoding="iso-8859-1")
            blocks = [block for block in re.split(r"\r?\n\r?\n", raw_headers) if block.strip()]
            lines = blocks[-1].splitlines() if blocks else []
            headers = dict((k.strip(), v.strip()) for line in lines[1:] if ":" in line for k, v in [line.split(":", 1)])
            normalized = httpx.Headers(headers)
            if metadata["TYPE"] and "content-type" not in normalized:
                normalized["content-type"] = metadata["TYPE"]
            if metadata["REDIRECT"] and "location" not in normalized:
                normalized["location"] = metadata["REDIRECT"]
            return httpx.Response(status, headers=normalized, content=body), body
        finally:
            if process.returncode is None:
                process.kill()
            await process.wait()
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)


async def _read_html_safely(body: bytes, operation: str, **arguments):
    """Isolate CPU-heavy HTML parsing so health, deadlines and cancellation work."""
    if len(body) > MAX_HTML_BYTES:
        raise GovernmentApiError("HTML source exceeds the size limit.")
    async with _html_slots:
        process = await asyncio.create_subprocess_exec(
            sys.executable, "-m", "acquisition_gov_mcp._html_worker", operation,
            json.dumps(arguments), stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            try:
                output, _ = await asyncio.wait_for(process.communicate(body), MAX_HTML_PARSE_SECONDS)
            except asyncio.TimeoutError as exc:
                raise GovernmentApiError("HTML parsing exceeded its 40-second time budget.") from exc
            if process.returncode or len(output) > MAX_HTML_WORKER_BYTES:
                raise GovernmentApiError("HTML parsing failed or exceeded its resource budget.")
            try:
                result = json.loads(output)
                if not isinstance(result, dict):
                    raise ValueError("invalid parser envelope")
            except (ValueError, TypeError) as exc:
                raise GovernmentApiError("HTML parser returned an invalid result.") from exc
            if "error" in result:
                # Input and upstream errors stay visible: MCP SDK 2.3 hides non-ToolError exceptions.
                if result.get("kind") in ("UserInputError", "ValueError"):
                    raise UserInputError(result["error"])
                raise GovernmentApiError(result["error"])
            if "result" not in result:
                raise GovernmentApiError("HTML parser returned an invalid result.")
            return result["result"]
        finally:
            if process.returncode is None:
                process.kill()
            await process.wait()


async def _fetch_cached(
    cache: _TTLCache,
    url: str,
    *,
    allowed_types: tuple[str, ...],
    max_bytes: int,
) -> tuple[bytes, str, str]:
    cached = cache.get(url)
    if cached is not None:
        return cached
    fetched = await _fetch_bytes(url, allowed_types=allowed_types, max_bytes=max_bytes)
    cache.set(url, fetched, size=len(fetched[0]))
    return fetched


async def _index() -> tuple[list[dict[str, Any]], str, str, str]:
    cached = _index_cache.get(RFO_INDEX_URL)
    if cached is not None:
        return cached
    body, _, final_url = await _fetch_bytes(
        RFO_INDEX_URL, allowed_types=("text/html",), max_bytes=MAX_HTML_BYTES
    )
    parts = await _read_html_safely(body, "index", source_url=final_url)
    if not parts:
        raise GovernmentApiError("The Acquisition.gov index structure was not recognized; no results can be confirmed.")
    entry = (parts, final_url, _sha(body), _now())
    _index_cache.set(RFO_INDEX_URL, entry)
    return entry


async def _read_pdf_safely(body: bytes, *, page_start: int, page_end: int | None, allow_all_pages: bool = False):
    """Keep PDF CPU/memory faults and cancellation outside the main event loop."""
    if len(body) > MAX_PDF_BYTES:
        raise UserInputError("PDF input exceeds the download limit.")
    args = [
        sys.executable, "-m", "acquisition_gov_mcp._pdf_worker",
        str(page_start), "none" if page_end is None else str(page_end),
    ]
    if allow_all_pages:
        args.append("all")
    async with _pdf_slots:
        process = await asyncio.create_subprocess_exec(
            *args,
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            try:
                output, _ = await asyncio.wait_for(process.communicate(body), MAX_PDF_PARSE_SECONDS)
            except asyncio.TimeoutError:
                return "", "error", ["PDF parsing exceeded its time budget; request fewer pages or inspect the source document."], {}, 0, 0
            if process.returncode or len(output) > MAX_PDF_WORKER_BYTES:
                return "", "error", ["PDF parsing failed or exceeded its resource budget; inspect the source document."], {}, 0, 0
            try:
                return tuple(json.loads(output))
            except (ValueError, TypeError):
                return "", "error", ["PDF parser returned an invalid result."], {}, 0, 0
        finally:
            if process.returncode is None:
                process.kill()
            await process.wait()


def _part_ranges(parts: list[int]) -> str:
    """Sorted part numbers as runs: [1, 2, 3, 5] -> "1-3, 5"."""
    runs: list[list[int]] = []
    for number in parts:
        if runs and number == runs[-1][1] + 1:
            runs[-1][1] = number
        else:
            runs.append([number, number])
    return ", ".join(str(a) if a == b else f"{a}-{b}" for a, b in runs)


async def _indexed_parts(excluding: int) -> list[int]:
    """Parts the official index lists, or [] when the index is unavailable."""
    try:
        parts, _, _, _ = await _index()
    except Exception:
        return []
    return sorted({item["part"] for item in parts} - {excluding})


# The Department of Defense's other name since September 2025; Acquisition.gov posts its documents under Defense.
_WAR_NAMES = {"department of war", "dept of war", "war department", "dow", "department of war dow"}


def _matching_agency_names(parts, query, extra=()):
    """Match posted labels consistently, including explicit acronym variants.

    extra: more labels to match against (the agencies of skipped off-site links)."""
    if not query:
        return set()
    normalize = lambda text: re.sub(r"[^a-z0-9]+", " ", text.casefold()).strip()
    names = {d["agency"] for part in parts for d in part["agency_deviations"]} | set(extra)
    needle = normalize(query)
    if not needle:
        return set()
    # Match whole normalized words/phrases: "State" must not match "States".
    # Partial agency names still work, and explicit acronym aliases expand below.
    needles = [needle, "department of defense"] if needle in _WAR_NAMES else [needle]
    direct = {name for name in names if any(f" {n} " in f" {normalize(name)} " for n in needles)}
    def acronym(name):
        match = re.search(
            r"(?:\(([A-Za-z][A-Za-z0-9]{1,9})\)|(?:^|\s)((?:Do[A-Z]|[A-Z][A-Z0-9]{1,9})))$",
            name,
        )
        if not match:
            return None
        token = match.group(1) or match.group(2)
        if sum(ch.isupper() for ch in token) >= 2:
            return token.upper()
        return None
    aliases = {acronym(name) for name in direct} - {None}
    return direct | {name for name in names if acronym(name) in aliases}


def _card_warnings_apply(parts, item, agency_filter) -> bool:
    """A card's skipped-link warning applies to an agency-filtered list only when
    the filter matches the agency that posted the skipped link."""
    skipped = item.get("skipped_link_agencies")
    if not agency_filter or skipped is None:
        return True
    return bool(_matching_agency_names(parts, agency_filter, extra=skipped) & set(skipped))


@mcp.tool(annotations={"title": "List FAR Overhaul parts", "readOnlyHint": True, "destructiveHint": False, "openWorldHint": True})
async def list_rfo_parts(
    part: int | None = None,
    agency: str | None = None,
    updated_since: str | None = None,
) -> dict[str, Any]:
    """List official RFO model parts and counts of posted agency deviations.

    All filters are optional. part: 1-53. agency: a posted agency name or acronym (e.g. "GSA", "Defense"); counts then cover that agency only. updated_since: YYYY-MM-DD; keeps parts whose index card was updated on or after that date (cards with no update date are kept, with a warning)."""
    wanted_part = _validate_part(part) if part is not None else None
    since = _validate_date(updated_since, "updated_since")
    agency_filter = " ".join(agency.split()).casefold() if agency and agency.strip() else None
    parts, source_url, digest, retrieved = await _index()
    matched_names = _matching_agency_names(parts, agency_filter)
    results: list[dict[str, Any]] = []
    for item in parts:
        if wanted_part is not None and item["part"] != wanted_part:
            continue
        if since and item["updated_date"] and item["updated_date"] < since:
            continue
        matches = [
            deviation
            for deviation in item["agency_deviations"]
            if not agency_filter or deviation["agency"] in matched_names
        ]
        if agency_filter and not matches:
            continue
        results.append(
            {
                key: value
                for key, value in item.items()
                if key not in ("agency_deviations", "skipped_link_agencies")
            }
            | {"agency_deviation_count": len(matches)}
        )
    warnings = ["This index documents posted sources; it does not decide which text governs a procurement."]
    if agency_filter and len(matched_names) > 1:
        warnings.append(f"Agency matching includes these posted labels and acronym variants: {sorted(matched_names)}.")
    warnings.extend(warning for item in results for warning in item.get("warnings", []))
    if since and any(item["updated_date"] is None for item in results):
        warnings.append("Entries without an update date were retained; they cannot be confirmed as updated since the requested date.")
    return {
        "source_url": source_url,
        "retrieved_at": retrieved,
        "content_sha256": digest,
        "count": len(results),
        "results": results,
        "warnings": warnings,
    }


@mcp.tool(annotations={"title": "Get FAR Overhaul model part", "readOnlyHint": True, "destructiveHint": False, "openWorldHint": True})
async def get_rfo_part(
    part: int,
    section: str | None = None,
    cursor: str | None = None,
    max_characters: int = DEFAULT_MAX_CHARACTERS,
) -> dict[str, Any]:
    """Return parsed, paginated model-deviation text for one FAR part.

    part: 1-53 (required). section: a heading or a section citation, e.g. "15.305", "FAR 15.305(a)(2)", "6.103-1" (en dashes are accepted) or "52.212-4 Alt I" (alternates are printed inside the base clause's text); a section from another part reads that part. max_characters: 1000-40000 (default 20000); values outside the range are clamped, with a warning. cursor: the next_cursor of a prior call, to read the next page of text."""
    wanted = _validate_part(part)
    # Slightly-off inputs are corrected, with a warning, rather than refused.
    maximum = min(max(max_characters, 1_000), MAX_OUTPUT_CHARACTERS)
    _validate_chunk_inputs(cursor, maximum)
    _validate_heading(section)
    adjusted: list[str] = []
    if maximum != max_characters:
        adjusted.append(f"max_characters {max_characters} is outside 1000 through {MAX_OUTPUT_CHARACTERS}; {maximum} was used.")
    number = _section_number(section)
    if alternate := _section_alternate(section):
        adjusted.append(
            f"Alternate {alternate} of {number} isn't a separate heading on the RFO model page, so {number} was returned; "
            "where the page has the alternate, it is printed in this text after the end of the clause or provision."
        )
    home = int(number.split(".", 1)[0]) if number else wanted
    if home != wanted and 1 <= home <= 53:
        adjusted.append(f"Section {number} is in FAR part {home}, so part {home} was read instead of part {wanted}.")
        wanted = home
    try:
        body, _, final_url = await _fetch_cached(
            _html_cache,
            f"{RFO_INDEX_URL}/far-overhaul-part-{wanted}",
            allowed_types=("text/html",),
            max_bytes=MAX_HTML_BYTES,
        )
    except RuntimeError as exc:
        # A part with no page (20 and 21 today): name the parts that have one.
        if not _PAGE_MISSING_RE.match(str(exc)) or not (listed := await _indexed_parts(wanted)):
            raise
        raise UserInputError(
            f"FAR part {wanted} has no RFO model page on Acquisition.gov. "
            f"Parts with model pages in the official RFO index: {_part_ranges(listed)}."
        ) from exc
    page = await _read_html_safely(body, "document", part=wanted, heading=section, cursor=cursor, maximum=maximum)
    return {
        "source_id": _source_id("model-part", final_url),
        "source_kind": "model_deviation",
        "agency": None,
        "far_parts": [wanted],
        "source_url": final_url,
        "effective_date": None,
        "expiration_date": None,
        "applicability_text": None,
        "retrieved_at": _now(),
        "content_sha256": _sha(body),
        "text_extraction_status": "complete",
        "warnings": [
            "RFO model text is not operative for an agency unless that agency adopts it through a deviation."
        ] + (["The page text does not state issuance or update dates; list_rfo_parts reports dates from the separate index cards."] if page["issuance_date"] is None and page["updated_date"] is None else []) + adjusted,
        "section": section,
        **page,
    }


@mcp.tool(annotations={"title": "List posted agency RFO deviations", "readOnlyHint": True, "destructiveHint": False, "openWorldHint": True})
async def list_rfo_agency_deviations(
    agency: str | None = None,
    part: int | None = None,
    limit: int = 100,
) -> dict[str, Any]:
    """List official agency-deviation links discovered through the RFO index.

    agency or part is required (at least one filter). agency: a posted agency name or acronym (e.g. "GSA", "NASA"). part: 1-53. limit: 1-250 (default 100); total_matches gives the full count. Pass a result's source_id to get_rfo_agency_deviation to read the PDF."""
    if not (agency and agency.strip()) and part is None:
        raise UserInputError("At least one filter is required: agency or part.")
    if not 1 <= limit <= 250:
        raise UserInputError("limit must be between 1 and 250.")
    wanted_part = _validate_part(part) if part is not None else None
    agency_filter = " ".join(agency.split()).casefold() if agency and agency.strip() else None
    parts, source_url, digest, retrieved = await _index()
    matched_names = _matching_agency_names(parts, agency_filter)
    matches: list[dict[str, Any]] = []
    for item in parts:
        if wanted_part is not None and item["part"] != wanted_part:
            continue
        for deviation in item["agency_deviations"]:
            if agency_filter and deviation["agency"] not in matched_names:
                continue
            matches.append(deviation | {"retrieved_at": retrieved})
    selected = matches[:limit]
    names = sorted({item["agency"] for item in matches})
    warnings = [
        "Documents are listed as posted; retrieve the PDF before relying on dates or applicability."
    ]
    warnings.extend(warning for item in parts if (wanted_part is None or item["part"] == wanted_part)
                    and _card_warnings_apply(parts, item, agency_filter) for warning in item.get("warnings", []))
    if agency_filter and len(names) > 1:
        warnings.append(f"The agency filter matched multiple normalized names: {names}.")
    if len(matches) > limit:
        warnings.append(f"Results were truncated from {len(matches)} to {limit}. Narrow the agency filter or query individual FAR parts to retrieve the remaining entries.")
    duplicate_count = len(matches) - len({(m["source_id"], tuple(m["far_parts"])) for m in matches})
    if duplicate_count:
        warnings.append(f"The official index contains {duplicate_count} duplicate entry or entries; they were preserved.")
    return {
        "source_url": source_url,
        "retrieved_at": retrieved,
        "content_sha256": digest,
        "count": len(selected),
        "total_matches": len(matches),
        "results": selected,
        "warnings": warnings,
    }


@mcp.tool(annotations={"title": "Get posted agency RFO deviation", "readOnlyHint": True, "destructiveHint": False, "openWorldHint": True})
async def get_rfo_agency_deviation(
    source_id: str,
    page_start: int = 1,
    page_end: int | None = None,
) -> dict[str, Any]:
    """Resolve an indexed source ID and return page-numbered official PDF text.

    source_id: "agency-deviation-" plus 20 lowercase hex characters, exactly as list_rfo_agency_deviations returns it. page_start (default 1) and page_end select up to 25 pages in increasing order; without page_end, 10 pages from page_start are read, and text_truncated says when pages were left out."""
    if not re.fullmatch(r"agency-deviation-[a-f0-9]{20}", source_id):
        raise UserInputError("source_id must come from list_rfo_agency_deviations.")
    if page_start < 1 or (page_end is not None and (page_end < page_start or page_end - page_start + 1 > MAX_PDF_PAGES)):
        raise UserInputError(f"page_start/page_end must select 1 through {MAX_PDF_PAGES} pages in increasing order.")
    parts, _, _, index_retrieved = await _index()
    discovered = [
        deviation
        for item in parts
        for deviation in item["agency_deviations"]
        if deviation["source_id"] == source_id
    ]
    if not discovered:
        raise UserInputError("source_id is not present in the current official RFO index.")
    target = discovered[0] | {
        "far_parts": sorted({part for item in discovered for part in item["far_parts"]})
    }
    body, _, final_url = await _fetch_cached(
        _pdf_cache,
        target["source_url"], allowed_types=("application/pdf",), max_bytes=MAX_PDF_BYTES
    )
    text, status, warnings, fields, total_pages, selected_end = await _read_pdf_safely(
        body, page_start=page_start, page_end=page_end
    )
    total_extracted_characters = len(text)
    text_truncated = total_extracted_characters > MAX_OUTPUT_CHARACTERS
    if text_truncated:
        text = text[:MAX_OUTPUT_CHARACTERS]
        warnings.append(
            f"Page-numbered text was truncated at {MAX_OUTPUT_CHARACTERS} characters; "
            "request a smaller page range to retrieve the omitted text."
        )
    # Pages past the window that the caller didn't choose to leave out (the default
    # ten pages, or the extraction cap ending the range early) make the text truncated.
    if total_pages and 0 < selected_end < total_pages and (page_end is None or selected_end < page_end):
        text_truncated = True
        warnings.append(
            f"Pages {selected_end + 1} through {total_pages} were left out; "
            f"call again with page_start={selected_end + 1} to read them."
        )
    if len(discovered) > 1:
        warnings.append(
            f"The same source appears {len(discovered)} times in the official index; duplicate metadata was preserved."
        )
    # A hand-checked date wins over one read from the PDF (an attached older memo can supply the wrong one).
    fields = fields | {"effective_date": _html.OVERRIDES["effective_dates"].get(target["source_url"], fields.get("effective_date"))}
    if fields["effective_date"] is None:
        warnings.append(NO_EFFECTIVE_DATE)
    return {
        **target,
        **fields,
        "source_url": final_url,
        "retrieved_at": _now(),
        "index_retrieved_at": index_retrieved,
        "content_sha256": _sha(body),
        "text_extraction_status": status,
        "warnings": plain_warnings(warnings),
        "total_pages": total_pages,
        "page_start": page_start,
        "page_end": selected_end,
        "page_numbered_text": text,
        "returned_characters": len(text),
        "total_extracted_characters": total_extracted_characters,
        "text_truncated": text_truncated,
        "duplicate_index_entries": [item for item in discovered[1:]],
    }


@mcp.tool(annotations={"title": "Get approved RFO guidance", "readOnlyHint": True, "destructiveHint": False, "openWorldHint": True})
async def get_rfo_guidance(
    resource: Literal["faq", "policy_and_guidance", "deviation_guidance"],
    heading: str | None = None,
    cursor: str | None = None,
) -> dict[str, Any]:
    """Return an allowlisted Acquisition.gov RFO FAQ or guidance resource.

    resource: one of faq, policy_and_guidance, deviation_guidance. heading: optional; returns the text from that heading (1-500 characters). cursor: the next_cursor of a prior call, to read the next page of text."""
    _validate_chunk_inputs(cursor, DEFAULT_MAX_CHARACTERS)
    heading = _validate_heading(heading)
    if resource not in GUIDANCE_URLS:
        raise UserInputError("resource must be faq, policy_and_guidance, or deviation_guidance.")
    url = GUIDANCE_URLS[resource]
    if resource == "deviation_guidance":
        body, _, final_url = await _fetch_cached(
            _pdf_cache,
            url, allowed_types=("application/pdf",), max_bytes=MAX_PDF_BYTES
        )
        text, status, warnings, fields, total_pages, _ = await _read_pdf_safely(
            body, page_start=1, page_end=None, allow_all_pages=True
        )
        if heading:
            lines = text.splitlines()
            indices = [i for i, line in enumerate(lines) if heading.casefold() in " ".join(line.split()).casefold()]
            if not indices:
                raise UserInputError(f"heading {heading!r} was not found in the guidance PDF.")
            text = "\n".join(lines[indices[0]:])
        page = _chunk(text, cursor, DEFAULT_MAX_CHARACTERS)
        return {
            "source_id": _source_id("guidance", final_url),
            "source_kind": "nonregulatory_guidance",
            "agency": "FAR Council",
            "far_parts": [],
            "source_url": final_url,
            "updated_date": None,
            **fields,
            "retrieved_at": _now(),
            "content_sha256": _sha(body),
            "text_extraction_status": status,
            "warnings": plain_warnings(warnings) + ["Guidance is not codified regulatory text."],
            "total_pages": total_pages,
            "heading": heading,
            **page,
        }
    body, _, final_url = await _fetch_cached(
        _html_cache,
        url, allowed_types=("text/html",), max_bytes=MAX_HTML_BYTES
    )
    page = await _read_html_safely(body, "document", resource=resource, heading=heading, cursor=cursor)
    return {
        "source_id": _source_id("guidance", final_url),
        "source_kind": "nonregulatory_guidance",
        "agency": "Acquisition.gov",
        "far_parts": [],
        "source_url": final_url,
        "effective_date": None,
        "expiration_date": None,
        "applicability_text": None,
        "retrieved_at": _now(),
        "content_sha256": _sha(body),
        "text_extraction_status": "complete",
        "warnings": ["Guidance is not codified regulatory text."],
        "heading": heading,
        **page,
    }


def _forbid_extra_params_on_all_tools() -> None:
    for tool in mcp._tool_manager.list_tools():
        model = tool.fn_metadata.arg_model
        model.model_config = {**model.model_config, "extra": "forbid"}
        model.model_rebuild(force=True)


_forbid_extra_params_on_all_tools()

# Plain words for argument problems, unknown tools, source failures and
# unexpected errors (the hosted Worker words them the same way).
_tool_errors.install(mcp, source=_SERVICE, site="acquisition.gov", translate=translate_error)


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()
