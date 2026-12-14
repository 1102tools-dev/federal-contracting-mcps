"""Regression tests for scripts/build_snapshot.py cache revalidation (PD-2)."""
from __future__ import annotations

import importlib.util
import io
from pathlib import Path
from unittest.mock import patch

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "build_snapshot.py"
spec = importlib.util.spec_from_file_location("build_snapshot", SCRIPT)
assert spec and spec.loader
build_snapshot = importlib.util.module_from_spec(spec)
spec.loader.exec_module(build_snapshot)


class _FakeResponse:
    def __init__(self, body: bytes, headers: dict[str, str]):
        self._buf = io.BytesIO(body)
        self.headers = headers

    def read(self) -> bytes:
        return self._buf.read()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def test_fetch_revalidates_cached_workbook_via_head_and_honors_no_cache(tmp_path: Path):
    url = "https://www.gsa.gov/test/FY2027_PerDiemMasterRatesFile.xls"
    calls: list[str] = []
    state = {
        "body": b"v1-workbook-bytes",
        "etag": '"etag-v1"',
        "last_mod": "Wed, 01 Oct 2026 00:00:00 GMT",
    }

    def fake_urlopen(req, timeout=60):
        calls.append(req.get_method())
        headers = {
            "Content-Length": str(len(state["body"])),
            "ETag": state["etag"],
            "Last-Modified": state["last_mod"],
        }
        return _FakeResponse(b"" if req.get_method() == "HEAD" else state["body"], headers)

    with patch.object(build_snapshot.urllib.request, "urlopen", side_effect=fake_urlopen):
        # First fetch downloads via GET and records validators.
        data1, meta1 = build_snapshot.fetch(url, tmp_path)
        assert data1 == b"v1-workbook-bytes"
        assert meta1["bytes"] == len(data1)
        assert calls == ["GET"]

        # Second fetch revalidates via HEAD and reuses cache without GET.
        calls.clear()
        data2, _ = build_snapshot.fetch(url, tmp_path)
        assert data2 == b"v1-workbook-bytes"
        assert calls == ["HEAD"]

        # Upstream changes ETag/content -> HEAD detects staleness and re-downloads via GET.
        calls.clear()
        state["body"] = b"v2-updated-workbook-bytes"
        state["etag"] = '"etag-v2"'
        data3, _ = build_snapshot.fetch(url, tmp_path)
        assert data3 == b"v2-updated-workbook-bytes"
        assert calls == ["HEAD", "GET"]

        # --no-cache skips HEAD and forces a fresh GET.
        calls.clear()
        data4, _ = build_snapshot.fetch(url, tmp_path, no_cache=True)
        assert data4 == b"v2-updated-workbook-bytes"
        assert calls == ["GET"]
