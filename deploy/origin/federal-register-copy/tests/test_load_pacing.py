"""load.py's shared pacing, 403 stop and writer lock (no network: urlopen is replaced)."""
from __future__ import annotations

import io
import os
import sys
import threading
import time
import urllib.error

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

import load  # noqa: E402


class _Resp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def test_pacing_is_shared_between_pacers(tmp_path, monkeypatch):
    calls: list[float] = []

    def fake_urlopen(req, timeout=0):
        calls.append(time.time())
        return _Resp(b"ok")

    monkeypatch.setattr(load.urllib.request, "urlopen", fake_urlopen)
    a = load.Paced(0.3, str(tmp_path))
    b = load.Paced(0.3, str(tmp_path))  # a second process would read the same files
    for p in (a, b, a, b):
        assert p.get("https://www.federalregister.gov/x") == b"ok"
    gaps = [y - x for x, y in zip(calls, calls[1:])]
    assert min(gaps) >= 0.28


def test_403_stops_and_blocks_every_pacer(tmp_path, monkeypatch):
    def forbidden(req, timeout=0):
        raise urllib.error.HTTPError(req.full_url, 403, "Forbidden", {}, None)

    monkeypatch.setattr(load.urllib.request, "urlopen", forbidden)
    with pytest.raises(load.Blocked) as first:
        load.Paced(0, str(tmp_path)).get("https://www.federalregister.gov/x")
    assert first.value.ours

    def never(req, timeout=0):  # pragma: no cover - must not be reached
        raise AssertionError("called the host during a block")

    monkeypatch.setattr(load.urllib.request, "urlopen", never)
    with pytest.raises(load.Blocked) as second:
        load.Paced(0, str(tmp_path)).get("https://www.federalregister.gov/y")
    assert not second.value.ours
    # Another host is not blocked.
    monkeypatch.setattr(load.urllib.request, "urlopen", lambda req, timeout=0: _Resp(b"gi"))
    assert load.Paced(0, str(tmp_path)).get("https://www.govinfo.gov/z") == b"gi"


def test_main_exit_codes_for_blocks(tmp_path, monkeypatch):
    def raise_blocked(ours):
        def fn(a):
            raise load.Blocked("blocked", ours=ours)
        return fn

    for ours, code in ((True, load.EX_TEMPFAIL), (False, 0)):
        monkeypatch.setattr(load, "cmd_snapshots", raise_blocked(ours))
        monkeypatch.setattr(sys, "argv", ["load.py", "--data", str(tmp_path), "snapshots"])
        with pytest.raises(SystemExit) as e:
            load.main()
        assert e.value.code == code


def test_writer_lock_skips_after_wait(tmp_path):
    held = threading.Event()
    release = threading.Event()

    def holder():
        with load.writer_lock(str(tmp_path), None) as ok:
            assert ok
            held.set()
            release.wait(5)

    t = threading.Thread(target=holder)
    t.start()
    held.wait(5)
    started = time.monotonic()
    with load.writer_lock(str(tmp_path), 0.6) as ok:
        assert not ok
    assert time.monotonic() - started >= 0.5
    release.set()
    t.join()
    with load.writer_lock(str(tmp_path), 0) as ok:
        assert ok


def test_refresh_skips_cleanly_while_another_writer_holds_the_lock(tmp_path, monkeypatch):
    called = []
    monkeypatch.setattr(load, "_refresh", lambda a: called.append(a))
    with load.writer_lock(str(tmp_path), None):
        # flock locks belong to the open file, so a second open in this process conflicts too.
        monkeypatch.setattr(sys, "argv", ["load.py", "--data", str(tmp_path), "refresh", "--lock-wait", "0.2"])
        load.main()
    assert called == []
    load.main()
    assert len(called) == 1
