# SPDX-License-Identifier: MIT
"""Regression tests for the 2026-12-14 silent-error audit fixes (S1-S5, S7, P1-P4)."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import sqlite3
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from bls_oews_mcp import http, server, snapshot


def _call(name: str, **kwargs):
    res = asyncio.run(server.mcp.call_tool(name, kwargs))
    if isinstance(res, tuple):
        return res[1]
    return json.loads(res.content[0].text)


# ---------------------------------------------------------------------------
# S1: igce_wage_benchmark under scope='national' with area_code
# ---------------------------------------------------------------------------

def test_s1_igce_national_clears_area_code_and_preserves_warning():
    data = _call("igce_wage_benchmark", occ_code="151252", area_code="47900")
    assert data["scope"] == "national"
    assert data["area_code"] is None
    assert data["area_name"] == "National"
    assert "area_code='47900' was ignored" in data["_note"]
    assert "BLS wages are base wages only" in data["_note"]


# ---------------------------------------------------------------------------
# S2: reject non-finite NaN / inf burden multipliers
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "kwargs",
    [
        {"burden_low": "nan"},
        {"burden_high": "nan"},
        {"burden_low": "inf", "burden_high": "nan"},
        {"burden_high": "inf"},
        {"burden_low": "-inf"},
    ],
)
def test_s2_igce_rejects_non_finite_burden(kwargs):
    with pytest.raises(Exception, match="finite"):
        _call("igce_wage_benchmark", occ_code="151252", **kwargs)


# ---------------------------------------------------------------------------
# S3: reject bool before numeric coercion & national area_code=0 under metro
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "tool,kwargs",
    [
        ("get_wage_data", {"occ_code": True}),
        ("get_wage_data", {"occ_code": "151252", "scope": "state", "area_code": True}),
        ("get_wage_data", {"occ_code": "151252", "year": True}),
        ("get_wage_data", {"occ_code": "151252", "industry": False}),
        ("igce_wage_benchmark", {"occ_code": "151252", "burden_low": True}),
        ("igce_wage_benchmark", {"occ_code": "151252", "burden_high": False}),
        ("compare_metros", {"occ_code": "151252", "metro_codes": [True]}),
        ("compare_occupations", {"occ_codes": [True]}),
    ],
)
def test_s3_rejects_boolean_before_numeric_coercion(tool, kwargs):
    with pytest.raises(Exception, match="boolean"):
        _call(tool, **kwargs)


def test_s3_metro_scope_national_area_code_zero_message():
    with pytest.raises(Exception, match="national area code"):
        _call("get_wage_data", occ_code="151252", scope="metro", area_code=0)
    with pytest.raises(Exception, match="national area code"):
        _call("compare_metros", occ_code="151252", metro_codes=[0])


# ---------------------------------------------------------------------------
# S4: compare_occupations rejects blank occ_codes & warns on ignored area_code
# ---------------------------------------------------------------------------

def test_s4_compare_occupations_rejects_blank_entries():
    with pytest.raises(Exception, match="cannot be empty"):
        _call("compare_occupations", occ_codes=["151252", "", "   "])


def test_s4_compare_occupations_national_area_code_emits_note():
    data = _call("compare_occupations", occ_codes=["151252"], scope="national", area_code="47900")
    assert data["area_code"] is None
    assert "area_code='47900' was ignored" in data["_note"]


# ---------------------------------------------------------------------------
# S5: compare_metros & compare_occupations no_data_reason, data_year, suppressed
# ---------------------------------------------------------------------------

def test_s5_compare_metros_nonexistent_metro_reason_and_flags():
    data = _call("compare_metros", occ_code="151252", metro_codes=["99999"])
    assert data["no_data"] is True
    assert data["data_year"] is None
    assert "99999" in data["no_data_reason"]
    assert "SOC code does not exist" not in data["no_data_reason"]
    assert data["metros"]["99999"]["suppressed"] is False


def test_s5_compare_metros_mixed_valid_and_invalid_not_marked_suppressed():
    data = _call("compare_metros", occ_code="151252", metro_codes=["47900", "99999"])
    assert data.get("no_data") is None
    assert data["data_year"] == "2025"
    assert data["metros"]["47900"]["numeric"] is not None
    assert data["metros"]["99999"]["suppressed"] is False
    assert "99999" in data["_note"]


def test_s5_compare_occupations_nonexistent_area_and_mixed_invalid_soc():
    bad_area = _call("compare_occupations", occ_codes=["151252"], scope="metro", area_code="99999")
    assert bad_area["no_data"] is True
    assert bad_area["data_year"] is None
    assert "area_code='99999' is not an OEWS area" in bad_area["no_data_reason"]
    assert bad_area["occupations"]["151252 (Software Developers)"]["suppressed"] is False

    mixed = _call("compare_occupations", occ_codes=["151252", "999999"])
    assert mixed.get("no_data") is None
    assert mixed["occupations"]["999999 (999999)"]["suppressed"] is False
    assert "999999" in mixed["_note"]


# ---------------------------------------------------------------------------
# S7: strict SOC dash validation & non-finite cell guard & multi-footnote join
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("bad_soc", ["-151252", "15-12-52", "151-252", "15--1252", "---"])
def test_s7_strict_soc_dash_rejected(bad_soc):
    with pytest.raises(Exception, match="SOC code"):
        _call("get_wage_data", occ_code=bad_soc)


def test_s7_parse_value_guards_non_finite_and_joins_footnotes():
    assert server._parse_value("inf", "04")["formatted"] == "[Unparseable: inf]"
    assert server._parse_value("nan", "03")["formatted"] == "[Unparseable: nan]"
    suppressed = server._parse_value("-", "04", ["Note A.", "Note B."])
    assert suppressed["formatted"] == "[Not published] Note A. Note B."


# ---------------------------------------------------------------------------
# P1: percent-encoded SQLite URI handles '#' and '?' in BLS_OEWS_DATA_DIR
# ---------------------------------------------------------------------------

def test_p1_snapshot_handles_hash_and_question_mark_in_path(tmp_path, monkeypatch):
    weird_dir = tmp_path / "dir#1?v=2"
    monkeypatch.setenv("BLS_OEWS_DATA_DIR", str(weird_dir))
    snapshot.database_path.cache_clear()
    snapshot._connection.cache_clear()
    snapshot.occupation_name.cache_clear()
    try:
        snapshot.verify()
        assert snapshot.occupation_name("151252") == "Software Developers"
    finally:
        snapshot.database_path.cache_clear()
        snapshot._connection.cache_clear()
        snapshot.occupation_name.cache_clear()


# ---------------------------------------------------------------------------
# P2: /health checks snapshot readiness (503 on SnapshotError)
# ---------------------------------------------------------------------------

def test_p2_health_returns_503_when_snapshot_unready(monkeypatch):
    monkeypatch.setattr(snapshot, "verify", lambda: (_ for _ in ()).throw(snapshot.SnapshotError("missing")))
    with TestClient(http.create_app()) as client:
        resp = client.get("/health", headers={"host": "localhost:8080"})
        assert resp.status_code == 503
        body = resp.json()
        assert body["status"] == "error"
        assert "SnapshotError" in body["error"]


# ---------------------------------------------------------------------------
# P3 & P4: build_oews_db manifest counts match SQLite tables & cache ETag check
# ---------------------------------------------------------------------------

def test_p3_builder_manifest_counts_match_sqlite_tables_with_unreferenced_rows(tmp_path, monkeypatch):
    script = Path(__file__).resolve().parents[1] / "scripts" / "build_oews_db.py"
    spec = importlib.util.spec_from_file_location("build_oews_db_p3", script)
    builder = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(builder)

    def tsv(header, rows):
        return "\r\n".join("\t".join(r) for r in [header, *rows]) + "\r\n"

    key = "OEUN0000000000000151252"
    data_rows = [[f"{key}{i:02d}", "2025", "A01", "100", ""] for i in range(1, 18)]
    files = {
        "oe.data.0.Current": tsv(builder.HEADERS["oe.data.0.Current"], data_rows),
        "oe.area": tsv(builder.HEADERS["oe.area"], [
            ["00", "0000000", "N", "National"],
            ["51", "5100000", "S", "Virginia"],  # unreferenced in cells
        ]),
        "oe.industry": tsv(builder.HEADERS["oe.industry"], [
            ["000000", "Cross-Industry", "0", "T", "0"],
            ["541500", "Computer Systems Design", "4", "T", "1"],  # unreferenced
        ]),
        "oe.occupation": tsv(builder.HEADERS["oe.occupation"], [
            ["151252", "Software Developers", "", "3", "T", "1"],
            ["131082", "Project Management Specialists", "", "3", "T", "2"],  # unreferenced
        ]),
        "oe.datatype": tsv(builder.HEADERS["oe.datatype"], [[f"{i:02d}", f"type {i}"] for i in range(1, 18)]),
        "oe.footnote": tsv(builder.HEADERS["oe.footnote"], [["8", "Estimate not released."]]),
        "oe.release": tsv(builder.HEADERS["oe.release"], [["2025A01", "May 2025"]]),
    }
    cache = tmp_path / "cache"
    cache.mkdir()
    for name, text in files.items():
        raw = text.encode("utf-8")
        (cache / name).write_bytes(raw)
        (cache / f".{name}.meta.json").write_text(json.dumps({
            "bytes": len(raw), "etag": '"v1"', "last_modified_raw": "2026-05-15",
        }) + "\n")

    monkeypatch.setattr(
        builder,
        "head",
        lambda url: {"last_modified": "2026-05-15", "etag": '"v1"', "bytes": (cache / url.rsplit("/", 1)[1]).stat().st_size},
    )
    out = tmp_path / "out"
    out.mkdir()
    manifest = builder.build(cache, out)
    # Must match SQLite table row counts (2 areas, 2 industries, 2 occupations), not just cell references.
    assert manifest["counts"]["areas"] == 2
    assert manifest["counts"]["industries"] == 2
    assert manifest["counts"]["occupations"] == 2
