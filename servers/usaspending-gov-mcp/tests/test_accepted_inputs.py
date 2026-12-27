"""search_awards sort spellings and bare contract numbers (Dec 27, 2026).

AI clients send sort='award_amount', and a contract number where a generated
award id belongs. No network is used.
"""
import asyncio
import json

import pytest

import usaspending_gov_mcp.server as srv

SEARCH = "/api/v2/search/spending_by_award/"
AWARD = "CONT_AWD_N0002424C0085_9700_N0002421D0001_9700"
OTHER = "CONT_AWD_N0002424C0085_4732_-NONE-_-NONE-"
IDV = "CONT_IDV_GS00Q14OADU131_4732"


def _setup(monkeypatch, contracts=(), idvs=(), more=False):
    calls = []

    async def get(path, params=None):
        calls.append((path, None))
        return {"id": 1}

    async def post(path, body):
        calls.append((path, body))
        if path == SEARCH:
            ids = idvs if "IDV_A" in body["filters"]["award_type_codes"] else contracts
            return {"results": [{"generated_internal_id": i, "Recipient Name": "ACME",
                                 "Awarding Agency": "Department of Defense"} for i in ids],
                    "page_metadata": {"hasNext": more}}
        return {"results": [], "page_metadata": {}}

    monkeypatch.setattr(srv, "_get", get)
    monkeypatch.setattr(srv, "_post", post)
    return calls


def _call(tool, **kwargs):
    r = asyncio.run(srv.mcp.call_tool(tool, kwargs))
    return getattr(r, "structured_content", None) or json.loads(r.content[0].text)


def _error(tool, **kwargs):
    with pytest.raises(Exception) as caught:
        _call(tool, **kwargs)
    return str(caught.value)


@pytest.mark.parametrize("award_type,sent,expected", [
    ("contracts", "award_amount", "Award Amount"),
    ("contracts", "awardAmount", "Award Amount"),
    ("contracts", "Award Amount", "Award Amount"),
    ("contracts", "last modified date", "Last Modified Date"),
    ("contracts", "naics_code", "naics_code"),
    ("idvs", "last_date_to_order", "Last Date to Order"),
    ("grants", "cfda_number", "CFDA Number"),
    ("loans", "loan_value", "Loan Value"),
    ("loans", "award_amount", "Loan Value"),
    ("loans", None, "Loan Value"),
])
def test_sort_spellings(monkeypatch, award_type, sent, expected):
    calls = _setup(monkeypatch)
    _call("search_awards", award_type=award_type, keywords=["water"], sort=sent)
    body = calls[-1][1]
    assert body["sort"] == expected and expected in body["fields"]


@pytest.mark.parametrize("award_type,sent", [
    ("contracts", "Action Date"), ("grants", "Loan Value"), ("idvs", "End Date"), ("contracts", ""),
])
def test_other_sorts_are_refused_with_the_choices(monkeypatch, award_type, sent):
    calls = _setup(monkeypatch)
    msg = _error("search_awards", award_type=award_type, keywords=["water"], sort=sent)
    assert "is not a field USAspending can sort" in msg and "Award Amount" in msg
    assert "not found" not in msg  # the hosted log would call it a missing record
    assert calls == []


def test_default_fields_are_all_sortable():
    for kind, fields in (("contracts", srv.DEFAULT_CONTRACT_FIELDS), ("idvs", srv.DEFAULT_IDV_FIELDS),
                         ("loans", srv.DEFAULT_LOAN_FIELDS), ("grants", srv.DEFAULT_GRANT_FIELDS)):
        for f in fields:
            if f not in ("NAICS", "PSC"):
                assert srv._award_sort_field(f, kind, fields) == f


def test_award_detail_resolves_one_match(monkeypatch):
    calls = _setup(monkeypatch, contracts=[AWARD])
    out = _call("get_award_detail", generated_award_id=" n0002424c0085 ")
    assert calls[0][1]["filters"]["award_ids"] == ["N0002424C0085", "n0002424c0085"]
    assert calls[-1][0] == f"/api/v2/awards/{AWARD}/"
    assert AWARD in out["award_id_note"]


def test_subawards_resolves_an_idv(monkeypatch):
    calls = _setup(monkeypatch, idvs=[IDV])
    out = _call("search_subawards", award_id="GS00Q14OADU131")
    assert calls[-1][1]["award_id"] == IDV and IDV in out["award_id_note"]


@pytest.mark.parametrize("tool,field", [
    ("get_award_detail", "generated_award_id"), ("search_subawards", "award_id")])
def test_several_matches_are_listed_not_guessed(monkeypatch, tool, field):
    calls = _setup(monkeypatch, contracts=[AWARD, OTHER])
    msg = _error(tool, **{field: "N0002424C0085"})
    assert AWARD in msg and OTHER in msg and "matches 2 awards" in msg
    assert [p for p, _ in calls] == [SEARCH]  # stops once it's ambiguous


def test_one_row_with_more_behind_it_is_not_unique(monkeypatch):
    _setup(monkeypatch, contracts=[AWARD], more=True)
    assert "at least" in _error("get_award_detail", generated_award_id="N0002424C0085")


def test_no_match_and_bad_ids(monkeypatch):
    calls = _setup(monkeypatch)
    msg = _error("get_award_detail", generated_award_id="W912QR25C0022")
    assert "no award with" in msg and "lookup_piid()" in msg  # logged as a missing record
    calls.clear()
    assert "not a valid generated award id" in _error("search_subawards", award_id="bogus")
    assert "path characters" in _error("get_award_detail", generated_award_id="CONT_AWD_a/../b")
    assert calls == []


def test_full_and_numeric_ids_need_no_lookup(monkeypatch):
    calls = _setup(monkeypatch)
    for i in (AWARD, "351200629"):
        assert "award_id_note" not in _call("get_award_detail", generated_award_id=i)
    assert [p for p, _ in calls] == [f"/api/v2/awards/{AWARD}/", "/api/v2/awards/351200629/"]
