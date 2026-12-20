"""Plain-words tool errors for the Python MCP servers.

Canonical copy: scripts/sync_tool_errors.py copies this file into each package
that uses it as _tool_errors.py (edit it here, then run the script).

`install(mcp, ...)` wraps the server's call_tool so that what a person sees is
plain words instead of SDK or pydantic internals:

- an argument problem reads "lookup_piid doesn't take a setting called 'bogus'.
  It accepts: ..." or "'part' must be a whole number (got 'fifteen')." instead
  of a pydantic ValidationError dump;
- an unknown tool reads "There's no tool named 'x' on this server. ...";
- an unexpected exception never shows its own text: it reads "Something went
  wrong reading <source>'s answer. ..." (its class name goes to stderr only).

Deliberate tool errors (ToolError and its subclasses) keep their text. Errors
are still raised as ToolError, with the original exception as __cause__, so
direct callers and tests see the same exception shape as before.

The hosted eCFR and Acquisition.gov Workers word argument errors the same way
(deploy/*/src/args.ts); their parity checks compare the text byte for byte.
"""
from __future__ import annotations

import sys
from collections.abc import Callable
from typing import Any

from mcp.server.mcpserver.exceptions import ToolError
from mcp.shared.exceptions import MCPError
from pydantic import ValidationError

_PREFIX = "Error executing tool "


def short_repr(value: Any) -> str:
    """repr(value), cut to its first 25 and last 24 UTF-8 bytes when over 50 (as pydantic shows inputs)."""
    text = repr(value)
    data = text.encode("utf-8")
    if len(data) <= 50:
        return text

    def is_start(i: int) -> bool:
        return i >= len(data) or (data[i] & 0xC0) != 0x80

    head = 25
    while not is_start(head):
        head -= 1
    tail = len(data) - 24
    while not is_start(tail):
        tail += 1
    return f"{data[:head].decode('utf-8')}...{data[tail:].decode('utf-8')}"


def _kind(error_type: str, msg: str) -> str | None:
    """What a value must be, in plain words, for one pydantic error type."""
    if error_type.startswith("int_") or error_type == "finite_number":
        return "a whole number"
    if error_type.startswith("bool_"):
        return "true or false"
    if error_type == "string_type":
        return "text"
    if error_type == "list_type":
        return "a list"
    if msg.startswith("Input should be "):
        return msg[len("Input should be "):]
    return None


def validation_message(tool: str, errors: list[dict[str, Any]], accepted: list[str]) -> str:
    """Plain sentences for a tool's argument errors (pydantic's errors() shape).

    Each error has "type", "loc" (field name first; then a union member name
    such as "str" or "int", or a list index), "msg" and "input".
    """
    sentences: list[str] = []
    extras: list[str] = []
    order: list[str] = []
    problems: dict[str, dict[str, Any]] = {}
    for error in errors:
        loc = list(error.get("loc") or ())
        error_type = str(error.get("type", ""))
        if error_type == "extra_forbidden":
            extras.append(str(loc[0]) if loc else "")
            continue
        field = str(loc[0]) if loc else "argument"
        subject = f"'{field}'"
        for part in loc[1:]:
            if isinstance(part, int):
                subject += f" entry {part + 1}"
        if error_type == "missing":
            key = f"missing:{subject}"
            if key not in problems:
                order.append(key)
                problems[key] = {"missing": True, "subject": subject}
            continue
        key = f"value:{subject}"
        if key not in problems:
            order.append(key)
            problems[key] = {"subject": subject, "kinds": [], "input": error.get("input"), "msgs": []}
        problem = problems[key]
        kind = _kind(error_type, str(error.get("msg", "")))
        if kind is None:
            problem["msgs"].append(str(error.get("msg", "")))
        elif kind not in problem["kinds"]:
            problem["kinds"].append(kind)
    for key in order:
        problem = problems[key]
        if problem.get("missing"):
            sentences.append(f"{problem['subject']} is required.")
            continue
        got = short_repr(problem["input"])
        if problem["kinds"]:
            sentences.append(f"{problem['subject']} must be {' or '.join(problem['kinds'])} (got {got}).")
        else:
            sentences.append(f"{problem['subject']} isn't valid (got {got}): {'; '.join(problem['msgs'])}.")
    if extras:
        names = ", ".join(short_repr(name) for name in sorted(extras))
        what = "a setting" if len(extras) == 1 else "settings"
        sentences.append(f"{tool} doesn't take {what} called {names}. It accepts: {', '.join(sorted(accepted))}.")
    return " ".join(sentences)


def unknown_tool_message(name: str) -> str:
    return f"There's no tool named {short_repr(name)} on this server. Check the tool list for the right name."


def unexpected_message(source: str, site: str) -> str:
    return f"Something went wrong reading {source}'s answer. Try again; if it keeps happening, check {site} directly."


def _accepted(mcp: Any, name: str) -> list[str]:
    try:
        tool = mcp._tool_manager.get_tool(name)
        return list((tool.parameters or {}).get("properties", {}))
    except Exception:
        return []


def _inner(name: str, exc: BaseException) -> BaseException:
    """The exception the tool itself raised, under the SDK's 'Error executing tool' wrapper."""
    inner = exc
    # mcp 2.4+ wraps a crash in UnexpectedToolError("Error executing tool X"),
    # a ToolError subclass; older releases use ToolError for both.
    while (type(inner).__name__ in ("ToolError", "UnexpectedToolError") and isinstance(inner, ToolError)
           and inner.__cause__ is not None and str(inner).startswith(f"{_PREFIX}{name}")):
        inner = inner.__cause__
    return inner


def plain_error(
    mcp: Any, name: str, exc: BaseException, *, source: str, site: str,
    translate: Callable[[BaseException], str | None] | None = None,
) -> tuple[str, BaseException]:
    """(the text to show, the exception it describes) for a failed call."""
    inner = _inner(name, exc)
    if isinstance(inner, ValidationError):
        errors = inner.errors(include_url=False)
        return f"{_PREFIX}{name}: {validation_message(name, errors, _accepted(mcp, name))}", inner
    if isinstance(inner, ToolError):
        text = str(inner)
        if inner is exc and inner.__cause__ is None and text == f"Unknown tool: {name}":
            return unknown_tool_message(name), inner
        if translate is not None:
            text = translate(inner) or text
        if text.startswith(_PREFIX):
            return text, inner
        return f"{_PREFIX}{name}: {text}", inner
    if translate is not None:
        translated = translate(inner)
        if translated:
            return f"{_PREFIX}{name}: {translated}", inner
    print(f"tool_error_unexpected tool={name} error={type(inner).__name__}", file=sys.stderr)
    return f"{_PREFIX}{name}: {unexpected_message(source, site)}", inner


def install(
    mcp: Any, *, source: str, site: str,
    translate: Callable[[BaseException], str | None] | None = None,
) -> None:
    """Wrap mcp.call_tool (MCPServer's handler calls it) so failures read as plain words.

    `translate(exc)` may return the text for an exception the tool raised (for
    example a stored or source error worded for people), or None to keep it.
    """
    original = mcp.call_tool

    async def call_tool(name: str, arguments: dict[str, Any], context: Any = None) -> Any:
        try:
            return await original(name, arguments, context)
        except MCPError:
            raise
        except Exception as exc:
            text, cause = plain_error(mcp, name, exc, source=source, site=site, translate=translate)
            raise ToolError(text) from cause

    mcp.call_tool = call_tool
