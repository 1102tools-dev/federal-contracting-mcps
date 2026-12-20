"""Input errors whose messages should reach the user."""

from mcp.server.mcpserver.exceptions import ToolError


class UserInputError(ValueError, ToolError):
    """Bad tool input. MCP SDK 2.3 shows ToolError text and hides other errors;
    subclassing ValueError keeps direct callers working."""


class GovernmentApiError(RuntimeError, ToolError):
    """A plain message about Acquisition.gov itself (down, slow, limiting, or
    refusing a page). ToolError keeps the text visible to the user; subclassing
    RuntimeError keeps direct callers working."""


# Plain words for source errors and PDF warnings, applied when shown. The raw
# text stays as raised (this server and the snapshot loader read it, e.g.
# "Acquisition.gov returned HTTP 404"); the hosted Worker rewords the stored
# copy the same way (deploy/acquisition-gov/src/tools.ts plainSourceError).
import re as _re

SOURCE_MOVED = "Acquisition.gov doesn't have this page right now; it may have moved. Check acquisition.gov directly."
SOURCE_REFUSED = (
    "Acquisition.gov refused this request right now. This is on the government's side; "
    "try again later, or read the page on acquisition.gov."
)
SOURCE_LIMITED = (
    "Acquisition.gov is limiting requests right now. This is on the government's side; "
    "wait a few minutes before trying again."
)
SOURCE_DOWN = "Acquisition.gov isn't responding right now. This is on the government's side; try again in a few minutes."
SOURCE_INDEX = (
    "Acquisition.gov's index page has changed in a way this server can't read yet, so no results can be confirmed. "
    "Read the index on acquisition.gov."
)
SOURCE_UNREADABLE = "Acquisition.gov sent this page in a form that couldn't be read. Try again later, or read it on acquisition.gov."


def plain_source_error(text: str) -> str:
    """A source error in plain words: what happened and what to do, no codes or internals."""
    if text.startswith("The government's "):
        return _re.sub(r" \((?:error|HTTP) \d{3}\)", " (it answered with an error)", text)
    status = _re.match(r"Acquisition\.gov returned HTTP (\d{3})(?!\d)", text)
    if status:
        code = int(status.group(1))
        if code in (404, 410):
            return SOURCE_MOVED
        if code == 429:
            return SOURCE_LIMITED
        return SOURCE_DOWN if code >= 500 else SOURCE_REFUSED
    if (text.startswith(("Network error calling", "System curl")) or "timed out" in text
            or "could not connect" in text):
        return SOURCE_DOWN
    if "index structure was not recognized" in text:
        return SOURCE_INDEX
    return SOURCE_UNREADABLE


def plain_warning(text: str) -> str:
    """A PDF warning in plain words (page failures name no exception classes)."""
    if m := _re.fullmatch(r"Page (\d+) extraction failed: \w+\.", text):
        return f"Page {m.group(1)} couldn't be read; consult the official PDF for its text."
    if m := _re.fullmatch(r"Page (\d+) OCR failed: \w+\.", text):
        return f"Page {m.group(1)} couldn't be read from its image either; consult the official PDF for its text."
    if m := _re.fullmatch(r"Page (\d+) outlined-text check failed: \w+\.", text):
        return (f"Page {m.group(1)} couldn't be fully checked for missing words; "
                "consult the official PDF before relying on exact wording.")
    if text.startswith("PDF parsing failed") or text == "PDF parser returned an invalid result.":
        return "The PDF couldn't be read. Consult the official PDF on acquisition.gov."
    if text.startswith("PDF parsing exceeded its time budget"):
        return "The PDF took too long to read. Request fewer pages, or consult the official PDF."
    return text


def plain_warnings(warnings: list[str]) -> list[str]:
    """PDF warnings in plain words; a page's generic "couldn't be read" is left out when a
    more specific warning names the same page (e.g. "Page 1 has unreadable font encoding")."""
    plain = [plain_warning(warning) for warning in warnings]
    kept = []
    for warning in plain:
        m = _re.fullmatch(r"Page (\d+) couldn't be read; consult the official PDF for its text\.", warning)
        if m and any(other != warning and other.startswith(f"Page {m.group(1)} ") for other in plain):
            continue
        kept.append(warning)
    return kept


def translate_error(exc: BaseException) -> str | None:
    """For _tool_errors.install: reword source failures; deliberate input errors keep their text."""
    if isinstance(exc, UserInputError):
        return None
    if isinstance(exc, (GovernmentApiError, RuntimeError)):
        return plain_source_error(str(exc))
    return None
