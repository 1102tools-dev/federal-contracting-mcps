# SPDX-License-Identifier: MIT
# Copyright (c) James Jenrette / 1102tools
"""Cross-process anti-burst pacing for 1102tools federal API clients."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import os
import tempfile
import threading
import time
import weakref
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, MutableMapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any

from filelock import FileLock, Timeout as FileLockTimeout
from platformdirs import user_cache_path

MIN_INTERVAL_ENV = "FEDERAL_API_MIN_INTERVAL_SECONDS"
PACING_DIR_ENV = "FEDERAL_API_PACING_DIR"

_PROCESS_LOCKS: weakref.WeakKeyDictionary[
    asyncio.AbstractEventLoop, dict[str, asyncio.Lock]
] = weakref.WeakKeyDictionary()
_PROCESS_LOCKS_GUARD = threading.Lock()


# --- User-facing wording ------------------------------------------------------
#
# One wording for all nine servers, local and hosted: say whose side the problem
# is on and how long to wait. Never include raw response bodies or exception text.

def minutes_text(seconds: float) -> str:
    """'about N minutes', rounded up, never less than one minute."""
    minutes = max(1, math.ceil(seconds / 60))
    return "about 1 minute" if minutes == 1 else f"about {minutes} minutes"


def government_unavailable_message(service: str, reason: str) -> str:
    """The government's API is down, slow, or sent something unreadable."""
    return (
        f"The government's {service} API isn't responding right now ({reason}). "
        "This is on the government's side; try again in a few minutes."
    )


def government_limited_message(
    service: str, retry_after_seconds: float | None = None, detail: str | None = None
) -> str:
    """The government's API is rate limiting us; give its wait time when it sent one."""
    wait = (
        f"Try again in {minutes_text(retry_after_seconds)}."
        if retry_after_seconds is not None
        else "Wait a few minutes before trying again."
    )
    extra = f" {detail}" if detail else ""
    return (
        f"The government's {service} API is limiting requests right now.{extra} "
        f"This is on the government's side. {wait}"
    )


def _process_lock(key: str) -> asyncio.Lock:
    """Return one same-loop lock for a pacing identity.

    ``filelock`` instances coordinate separate processes, but distinct lock
    objects for the same path can deadlock when concurrent coroutines acquire
    them from the same process. This registry serializes those coroutines
    before any file-lock acquisition while retaining the cross-process gate.
    """

    loop = asyncio.get_running_loop()
    with _PROCESS_LOCKS_GUARD:
        loop_locks = _PROCESS_LOCKS.setdefault(loop, {})
        return loop_locks.setdefault(key, asyncio.Lock())


def _finite_non_negative(raw: str, *, variable: str) -> float:
    try:
        value = float(raw)
    except ValueError as exc:
        raise RuntimeError(
            f"{variable} must be a finite, non-negative number of seconds."
        ) from exc
    if not math.isfinite(value) or value < 0:
        raise RuntimeError(
            f"{variable} must be a finite, non-negative number of seconds."
        )
    return value


def _retry_after_epoch(value: str | None, now: float) -> float | None:
    if value is None or not value.strip():
        return None
    cleaned = value.strip()
    try:
        seconds = _finite_non_negative(cleaned, variable="Retry-After")
        return now + seconds
    except RuntimeError:
        pass
    try:
        parsed = parsedate_to_datetime(cleaned)
    except (TypeError, ValueError, OverflowError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return max(now, parsed.timestamp())


def _safe_headers(headers: Mapping[str, str]) -> dict[str, str]:
    wanted = {
        "retry-after": "retry_after",
        "x-ratelimit-limit": "limit",
        "x-ratelimit-remaining": "remaining",
        "x-ratelimit-reset": "reset",
        "ratelimit-limit": "limit",
        "ratelimit-remaining": "remaining",
        "ratelimit-reset": "reset",
    }
    result: dict[str, str] = {}
    for name, value in headers.items():
        target = wanted.get(name.lower())
        if target and target not in result:
            result[target] = str(value)[:200]
    return result


@dataclass
class RequestSlot:
    """State for one paced upstream request while its process lock is held."""

    now: Callable[[], float]
    cooldown_until: float = 0.0
    diagnostics: dict[str, str] = field(default_factory=dict)

    def observe_response(self, response: Any) -> None:
        headers = getattr(response, "headers", {}) or {}
        self.diagnostics = _safe_headers(headers)
        if getattr(response, "status_code", None) != 429:
            return
        retry_at = _retry_after_epoch(self.diagnostics.get("retry_after"), self.now())
        if retry_at is not None:
            self.cooldown_until = max(self.cooldown_until, retry_at)

    def raise_if_rate_limited(
        self,
        response: Any,
        *,
        service: str,
        guidance: str | None = None,
        error_type: type[Exception] = RuntimeError,
    ) -> None:
        """Raise the plain government-limit message for a 429.

        `guidance` is an optional plain fact for the user (such as a key's hourly
        limit). Packages pass their ToolError subclass as `error_type` so the
        message reaches the user instead of the SDK's generic error.
        """
        if getattr(response, "status_code", None) != 429:
            return
        now = self.now()
        retry_at = _retry_after_epoch(self.diagnostics.get("retry_after"), now)
        wait = None if retry_at is None else retry_at - now
        raise error_type(government_limited_message(service, wait, guidance))


class FederalApiPacer:
    """Coordinate minimum intervals and provider cooldowns across processes."""

    def __init__(
        self,
        *,
        bucket: str,
        default_interval: float,
        credential: str | None = None,
        environment: MutableMapping[str, str] | None = None,
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        pacing_dir: Path | None = None,
    ) -> None:
        if not bucket.strip():
            raise ValueError("bucket must not be empty")
        if not math.isfinite(default_interval) or default_interval < 0:
            raise ValueError("default_interval must be finite and non-negative")
        self.bucket = bucket.strip().lower()
        self.default_interval = float(default_interval)
        self.credential = credential.strip() if credential else None
        self.environment = environment if environment is not None else os.environ
        self.clock = clock
        self.sleep = sleep
        self._pacing_dir = pacing_dir

    def configured_interval(self) -> float:
        raw = self.environment.get(MIN_INTERVAL_ENV)
        if raw is None or not raw.strip():
            return self.default_interval
        return _finite_non_negative(raw.strip(), variable=MIN_INTERVAL_ENV)

    def _root(self) -> Path:
        if self._pacing_dir is not None:
            root = self._pacing_dir
        else:
            override = self.environment.get(PACING_DIR_ENV, "").strip()
            root = Path(override).expanduser() if override else (
                user_cache_path("1102tools") / "federal-api-pacing"
            )
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
        return root

    def _identity(self) -> str:
        secret_fingerprint = "public"
        if self.credential:
            secret_fingerprint = hashlib.sha256(
                self.credential.encode("utf-8")
            ).hexdigest()
        material = f"{self.bucket}\0{secret_fingerprint}".encode("utf-8")
        return hashlib.sha256(material).hexdigest()[:32]

    @staticmethod
    def _read_state(path: Path) -> dict[str, float]:
        try:
            raw = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return {}
        except OSError as exc:
            logging.getLogger(__name__).warning(
                "Unreadable pacing state at %s (%s); resetting state.", path, exc
            )
            return {}
        try:
            data = json.loads(raw)
        except (ValueError, TypeError) as exc:
            logging.getLogger(__name__).warning(
                "Corrupt pacing state at %s (%s); resetting state.", path, exc
            )
            return {}
        if not isinstance(data, dict):
            logging.getLogger(__name__).warning(
                "Invalid pacing state at %s (expected JSON object); resetting state.", path
            )
            return {}
        state: dict[str, float] = {}
        for key in ("last_completed", "cooldown_until"):
            value = data.get(key)
            if isinstance(value, (int, float)) and math.isfinite(value) and value >= 0:
                state[key] = float(value)
        return state

    @staticmethod
    def _write_state(path: Path, state: Mapping[str, float]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd, temporary = tempfile.mkstemp(prefix=path.name, dir=path.parent)
        temporary_path = Path(temporary)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(dict(state), stream, sort_keys=True, separators=(",", ":"))
                stream.write("\n")
            os.chmod(temporary_path, 0o600)
            os.replace(temporary_path, path)
        finally:
            temporary_path.unlink(missing_ok=True)

    @asynccontextmanager
    async def request_slot(self) -> AsyncIterator[RequestSlot]:
        interval = self.configured_interval()
        if interval == 0:
            yield RequestSlot(now=self.clock)
            return
        root = self._root()
        identity = self._identity()
        state_path = root / f"{identity}.json"
        process_lock = _process_lock(f"{root.resolve()}::{identity}")

        async with process_lock:
            # Acquire/release on the event-loop thread: filelock tracks ownership
            # and deadlock detection per thread. Nonblocking polling avoids both
            # event-loop blocking and orphaned acquisitions on cancellation.
            lock = FileLock(str(root / f"{identity}.lock"), mode=0o600)
            while True:
                try:
                    lock.acquire(timeout=0)
                    break
                except FileLockTimeout:
                    await asyncio.sleep(0.05)
            slot = RequestSlot(now=self.clock)
            state: dict[str, float] = {}
            entered = False
            try:
                state = self._read_state(state_path)
                now = self.clock()
                ready_at = max(
                    state.get("last_completed", 0.0) + interval,
                    state.get("cooldown_until", 0.0),
                )
                if ready_at > now:
                    await self.sleep(ready_at - now)
                entered = True
                yield slot
            finally:
                try:
                    if entered:
                        state["last_completed"] = self.clock()
                        state["cooldown_until"] = max(
                            state.get("cooldown_until", 0.0), slot.cooldown_until
                        )
                        write_task = asyncio.create_task(
                            asyncio.to_thread(self._write_state, state_path, state)
                        )
                        cancelled: asyncio.CancelledError | None = None
                        while True:
                            try:
                                await asyncio.shield(write_task)
                                break
                            except asyncio.CancelledError as exc:
                                cancelled = exc
                        if cancelled is not None:
                            raise cancelled
                finally:
                    lock.release()


def utc_timestamp(epoch: float) -> str:
    """Return a stable diagnostic timestamp without exposing local paths."""
    return datetime.fromtimestamp(epoch, tz=timezone.utc).isoformat()
