import server


def test_cancelled_while_queued_skips_work(monkeypatch):
    called = []
    monkeypatch.setattr(server, "_answer_sync", lambda *a: called.append(a) or {"ok": 1})
    assert server._run_tracked({"cancelled": True}, "POST", "/x", None, {}) == {"pass": "timeout"}
    assert called == []
    assert server._run_tracked({}, "POST", "/x", None, {}) == {"ok": 1}


def test_busy_limit_is_short():
    assert 0 < server.BUSY_SECONDS <= server.QUERY_SECONDS
