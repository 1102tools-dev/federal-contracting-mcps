import server


def test_cancelled_while_queued_skips_work(monkeypatch):
    called = []
    monkeypatch.setattr(server, "_answer_sync", lambda *a: called.append(a) or {"ok": 1})
    assert server._run_tracked({"cancelled": True}, "POST", "/x", None, {}) == {"pass": "timeout"}
    assert called == []
    assert server._run_tracked({}, "POST", "/x", None, {}) == {"ok": 1}


def test_busy_limit_is_short():
    assert 0 < server.BUSY_SECONDS <= server.QUERY_SECONDS


def test_keyword_transaction_search_detected():
    assert server._has_keywords({"filters": {"keywords": ["radar"]}})
    assert not server._has_keywords({"filters": {"naics_codes": ["541512"]}})
    assert not server._has_keywords(None)
    assert 0 < server.TX_KEYWORD_SECONDS <= server.QUERY_SECONDS


def test_warming_passes_only_while_building(monkeypatch):
    monkeypatch.setattr(server, "WARM_AT_START", True)
    with server._WARM_LOCK:
        old = server._WARM["state"]
        server._WARM["state"] = "building"
    try:
        assert server._warming()
        with server._WARM_LOCK:
            server._WARM["state"] = "ready"
        assert not server._warming()
        with server._WARM_LOCK:
            server._WARM["state"] = "failed"
        assert not server._warming()
    finally:
        with server._WARM_LOCK:
            server._WARM["state"] = old


def test_prime_never_raises(monkeypatch):
    def boom(*a):
        raise RuntimeError("x")
    monkeypatch.setattr(server, "_answer_sync", boom)
    server._prime()
