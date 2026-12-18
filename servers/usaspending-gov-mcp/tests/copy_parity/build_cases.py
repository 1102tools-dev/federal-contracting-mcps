"""Build cases.json for run_parity.py from real identifiers on the live API.

Makes a handful of seed searches (paced to one live call per 2 seconds),
then writes cases whose request bodies match exactly what the
usaspending-gov-mcp tools send (search_awards, get_award_count,
spending_over_time, spending_by_category, get_transactions,
get_idv_children, get_idv_activity, lookup_piid, spending_by_transaction,
awards_last_updated). Standard library + httpx only. Run with `python -I`.

    python -I build_cases.py              # no live calls: stored real identifiers
    python -I build_cases.py --seed-live  # six live seed searches, FY2008-FY2023 awards
"""

from __future__ import annotations

import json
import pathlib
import sys
import time
from typing import Any

import httpx

LIVE_URL = "https://api.usaspending.gov"
USER_AGENT = "1102tools-parity/1.0"
HERE = pathlib.Path(__file__).resolve().parent
COPY_THROUGH = "2023-09-30"  # last date in the copy's first load (FY2007-FY2023)
EARLIEST = "2007-10-01"      # server._EARLIEST_SEARCH_DATE

# --- Mirrors of constants.py / server.py (keep in step with the MCP) --------

GROUPS = {
    "contracts": ["A", "B", "C", "D"],
    "idvs": ["IDV_A", "IDV_B", "IDV_B_A", "IDV_B_B", "IDV_B_C", "IDV_C", "IDV_D", "IDV_E"],
    "grants": ["02", "03", "04", "05", "F001", "F002"],
    "loans": ["07", "08", "F003", "F004"],
    "direct_payments": ["06", "10", "F006", "F007"],
    "other": ["09", "11", "-1", "F005", "F008", "F009", "F010"],
}
CONTRACT_FIELDS = [
    "Award ID", "Recipient Name", "Recipient UEI", "Description", "Awarding Agency",
    "Awarding Sub Agency", "Funding Agency", "Award Amount", "Total Outlays",
    "Contract Award Type", "Start Date", "End Date", "NAICS", "PSC",
    "generated_internal_id", "Last Modified Date",
]
IDV_FIELDS = [
    "Award ID", "Recipient Name", "Recipient UEI", "Description", "Awarding Agency",
    "Awarding Sub Agency", "Award Amount", "Start Date", "Last Date to Order", "NAICS",
    "PSC", "generated_internal_id", "Last Modified Date",
]
GRANT_FIELDS = [
    "Award ID", "Recipient Name", "Recipient UEI", "Description", "Award Amount",
    "Total Outlays", "Award Type", "Awarding Agency", "Awarding Sub Agency",
    "Funding Agency", "Start Date", "End Date", "CFDA Number", "generated_internal_id",
    "Last Modified Date",
]
PIID_FIELDS = {
    "contract": ["Award ID", "Recipient Name", "Description", "Award Amount", "Start Date",
                 "End Date", "Awarding Agency", "Awarding Sub Agency", "generated_internal_id"],
    "idv": ["Award ID", "Recipient Name", "Description", "Award Amount", "Start Date",
            "Last Date to Order", "Awarding Agency", "Awarding Sub Agency",
            "generated_internal_id"],
}
TX_FIELDS = ["Action Date", "Mod", "Award ID", "Action Type", "Awarding Agency",
             "Recipient Name", "Transaction Amount", "Transaction Description",
             "internal_id", "generated_internal_id"]

DOD, NAVY, ARMY = "Department of Defense", "Department of the Navy", "Department of the Army"
AF = "Department of the Air Force"
VA, GSA, HHS = ("Department of Veterans Affairs", "General Services Administration",
                "Department of Health and Human Services")


def fy(year: int) -> tuple[str, str]:
    return f"{year - 1}-10-01", f"{year}-09-30"


def filters(*, keywords=None, award_type_codes=None, awarding_agency=None,
            awarding_subagency=None, funding_agency=None, recipient_name=None,
            recipient_uei=None, award_ids=None, naics_codes=None, psc_codes=None,
            set_aside=None, extent=None, pricing=None, start=None, end=None,
            date_type=None, amount_min=None, amount_max=None, pop_state=None,
            def_codes=None, program_numbers=None) -> dict[str, Any]:
    """Same keys, order and normalization as server._build_filters."""
    f: dict[str, Any] = {}
    if keywords is not None:
        f["keywords"] = [k.strip() for k in keywords]
    if award_type_codes:
        f["award_type_codes"] = award_type_codes
    agencies = []
    if awarding_subagency:
        e = {"type": "awarding", "tier": "subtier", "name": awarding_subagency}
        if awarding_agency:
            e["toptier_name"] = awarding_agency
        agencies.append(e)
    elif awarding_agency:
        agencies.append({"type": "awarding", "tier": "toptier", "name": awarding_agency})
    if funding_agency:
        agencies.append({"type": "funding", "tier": "toptier", "name": funding_agency})
    if agencies:
        f["agencies"] = agencies
    terms = []
    if recipient_name:
        terms.append(recipient_name.strip())
    if recipient_uei:
        terms.append(recipient_uei.strip().upper())
    if terms:
        f["recipient_search_text"] = terms
    if award_ids:
        f["award_ids"] = [str(a).upper() for a in award_ids]
    if naics_codes:
        f["naics_codes"] = [str(c) for c in naics_codes]
    if psc_codes:
        f["psc_codes"] = [str(c) for c in psc_codes]
    if set_aside:
        f["set_aside_type_codes"] = [c.upper() for c in set_aside]
    if extent:
        f["extent_competed_type_codes"] = [c.upper() for c in extent]
    if pricing:
        f["contract_pricing_type_codes"] = [c.upper() for c in pricing]
    if start or end:
        p = {"start_date": start or EARLIEST, "end_date": end or "2099-09-30"}
        if date_type:
            p["date_type"] = date_type
        f["time_period"] = [p]
    if amount_min is not None or amount_max is not None:
        b = {}
        if amount_min is not None:
            b["lower_bound"] = float(amount_min)
        if amount_max is not None:
            b["upper_bound"] = float(amount_max)
        f["award_amounts"] = [b]
    if pop_state:
        f["place_of_performance_locations"] = [{"country": "USA", "state": pop_state.upper()}]
    if def_codes:
        f["def_codes"] = [str(c) for c in def_codes]
    if program_numbers:
        f["program_numbers"] = program_numbers
    return f


def search_awards_body(award_type="contracts", sort=None, order="desc", limit=25, page=1, **kw):
    fields = list({"contracts": CONTRACT_FIELDS, "idvs": IDV_FIELDS,
                   "grants": GRANT_FIELDS}[award_type])
    sort = sort or "Award Amount"
    if sort not in fields:
        fields.append(sort)
    return {"subawards": False, "limit": limit, "page": page, "sort": sort, "order": order,
            "filters": filters(award_type_codes=GROUPS[award_type], **kw), "fields": fields}


def piid_search_body(flt: dict[str, Any], kind: str, limit: int = 5):
    group = "contracts" if kind == "contract" else "idvs"
    return {"subawards": False, "limit": limit, "page": 1, "sort": "Award Amount",
            "order": "desc", "filters": {**flt, "award_type_codes": GROUPS[group]},
            "fields": PIID_FIELDS[kind]}


def window_needs_recent(body_filters: dict[str, Any]) -> bool:
    tp = body_filters.get("time_period")
    if not tp:
        return True
    return tp[0]["end_date"] > COPY_THROUGH


# --- Live seeding -----------------------------------------------------------

class Live:
    def __init__(self) -> None:
        self.c = httpx.Client(base_url=LIVE_URL, timeout=90,
                              headers={"User-Agent": USER_AGENT})
        self.last = 0.0

    def post(self, path: str, body: dict[str, Any]) -> dict[str, Any]:
        for attempt in (1, 2):
            wait = self.last + 2.05 - time.monotonic()
            if wait > 0:
                time.sleep(wait)
            self.last = time.monotonic()
            try:
                r = self.c.post(path, json=body)
                if r.status_code < 500:
                    r.raise_for_status()
                    return r.json()
            except httpx.TimeoutException:
                pass
            if attempt == 1:
                time.sleep(10)
        raise RuntimeError(f"live seed call failed: {path}")


def old(row: dict[str, Any]) -> bool:
    lm = row.get("Last Modified Date") or ""
    return bool(lm) and lm[:10] <= COPY_THROUGH


# Real identifiers already observed on the live API (repo live tests and an
# earlier probe of the OASIS IDV), for building cases with no live calls.
# "recent" means the award is known or likely to have actions after FY2023.
# Recency was not re-checked when written: such cases carry recency_unverified.
OFFLINE_CONTRACTS = [
    ("CONT_AWD_GSQ0015AJ0047_4732_GS00Q14OADU108_4732", False),
    ("CONT_AWD_0001_9700_W52P1J05D0003_9700", False),
    ("CONT_AWD_0001_9700_FA852612D0001_9700", False),
    ("CONT_AWD_70Z02319FADW01000_7008_GS00Q14OADU108_4732", True),
    ("CONT_AWD_N0002417C2100_9700_-NONE-_-NONE-", True),
    ("CONT_AWD_89233018CNR000004_8900_-NONE-_-NONE-", True),
    ("CONT_AWD_89243318CFE000003_8900_-NONE-_-NONE-", True),
    ("CONT_AWD_89243218CNE000001_8900_-NONE-_-NONE-", True),
    ("CONT_AWD_89233119CNA000063_8900_-NONE-_-NONE-", True),
    ("CONT_AWD_89233120CNA000134_8900_-NONE-_-NONE-", True),
    ("CONT_AWD_89233122CNA000255_8900_-NONE-_-NONE-", True),
    ("CONT_AWD_89233122CNA000267_8900_-NONE-_-NONE-", True),
    ("CONT_AWD_89233123CNA000311_8900_-NONE-_-NONE-", True),
    ("CONT_AWD_89303321CEM000080_8900_-NONE-_-NONE-", True),
    ("CONT_AWD_89243322CFE000071_8900_-NONE-_-NONE-", True),
    ("CONT_AWD_89243322PFE000564_8900_-NONE-_-NONE-", True),
    ("CONT_AWD_89233121FNA400401_8900_89233121DNA000037_8900", True),
    ("CONT_AWD_47QFCA22F0047_4732_GS00Q14OADU108_4732", True),
    ("CONT_AWD_W912DY23C0003_9700_-NONE-_-NONE-", True),
    ("CONT_AWD_89233124CNA000365_8900_-NONE-_-NONE-", True),
    ("CONT_AWD_89243024CSC000002_8900_-NONE-_-NONE-", True),
    ("CONT_AWD_89243324PFE000820_8900_-NONE-_-NONE-", True),
    ("CONT_AWD_89233124FNA400637_8900_89233121DNA000037_8900", True),
    ("CONT_AWD_N0002424C0085_9700_N0002421D0001_9700", True),
    ("CONT_AWD_W912QR25C0022_9700_-NONE-_-NONE-", True),
    ("CONT_AWD_89243325PFE000832_8900_-NONE-_-NONE-", True),
    ("CONT_AWD_89233125FNA400696_8900_89233125DNA000062_8900", True),
    ("CONT_AWD_89503125FWA400663_8900_47QRCA25DSF32_4732", True),
    ("CONT_AWD_H9821025FE010_9700_GS00Q14OADU108_4732", True),
    ("CONT_AWD_47QFMA25F0006_4732_GS00Q14OADU108_4732", True),
]
OFFLINE_IDVS = [
    ("CONT_IDV_GS09Q11DLD7008_4732", False),
    ("CONT_IDV_FA852612D0001_9700", False),
    ("CONT_IDV_W91QUZ06D0010_9700", False),   # base award may predate FY2007
    ("CONT_IDV_W52P1J05D0003_9700", False),   # base award may predate FY2007
    ("CONT_IDV_GS00Q14OADU131_4732", True),
    ("CONT_IDV_N0001920D0001_9700", True),
    ("CONT_IDV_W91YTZ23A0001_9700", True),
    ("CONT_IDV_N0002421D0001_9700", True),
    ("CONT_IDV_89233121DNA000037_8900", True),
    ("CONT_IDV_89233125DNA000062_8900", True),
    ("CONT_IDV_47QRCA25DSF32_4732", True),
]
OFFLINE_UEIS = ["ZFN2JJXBLZT3"]


def _row(gid: str, recent: bool, unverified: bool, uei: str | None = None) -> dict[str, Any]:
    parts = gid.split("_")
    return {"generated_internal_id": gid, "Award ID": parts[2], "Recipient UEI": uei,
            "_recent": recent, "_unverified": unverified}


def live_pools() -> dict[str, list[dict[str, Any]]]:
    """Seed pools from live searches (FY2008-FY2023 awards not modified after FY2023)."""
    live = Live()
    seeds: dict[str, list[dict[str, Any]]] = {}
    seed_specs = {
        "dod_fy2010": search_awards_body(awarding_agency=DOD, start=fy(2010)[0], end=fy(2010)[1],
                                         date_type="new_awards_only", amount_min=1e6,
                                         amount_max=5e7, limit=40),
        "va_fy2012": search_awards_body(awarding_agency=VA, start=fy(2012)[0], end=fy(2012)[1],
                                        date_type="new_awards_only", amount_min=1e5,
                                        amount_max=2e6, limit=25),
        "hhs_fy2016": search_awards_body(awarding_agency=HHS, start=fy(2016)[0], end=fy(2016)[1],
                                         date_type="new_awards_only", amount_min=5e5,
                                         amount_max=1e7, limit=25),
        "orders_fy2014": search_awards_body(awarding_agency=DOD, awarding_subagency=ARMY,
                                            start=fy(2014)[0], end=fy(2014)[1],
                                            date_type="new_awards_only", amount_min=5e5,
                                            amount_max=5e6, limit=40),
        "gsa_idv_fy2012": search_awards_body("idvs", awarding_agency=GSA, start=fy(2012)[0],
                                             end=fy(2012)[1], date_type="new_awards_only",
                                             limit=40, sort="Start Date"),
        "dod_idv_fy2009": search_awards_body("idvs", awarding_agency=DOD, start=fy(2009)[0],
                                             end=fy(2009)[1], date_type="new_awards_only",
                                             amount_min=1e5, limit=40),
    }
    for name, body in seed_specs.items():
        print(f"seed {name}", file=sys.stderr, flush=True)
        seeds[name] = live.post("/api/v2/search/spending_by_award/", body).get("results") or []

    def take(*names):
        out, seen = [], set()
        for name in names:
            for r in seeds[name]:
                gid = r.get("generated_internal_id")
                if gid and old(r) and gid not in seen:
                    seen.add(gid)
                    out.append({**r, "_recent": False, "_unverified": False})
        return out

    # Interleave definitive contracts and orders for variety.
    contracts = take("dod_fy2010", "orders_fy2014", "va_fy2012", "hhs_fy2016")
    idvs = take("gsa_idv_fy2012", "dod_idv_fy2009")
    return {"contracts": contracts, "idvs": idvs,
            "ueis": [r["Recipient UEI"] for r in contracts if r.get("Recipient UEI")][:6]}


def offline_pools() -> dict[str, list[Any]]:
    return {"contracts": [_row(g, r, True) for g, r in OFFLINE_CONTRACTS],
            "idvs": [_row(g, r, True) for g, r in OFFLINE_IDVS],
            "ueis": list(OFFLINE_UEIS)}


def main() -> int:
    seed_live = "--seed-live" in sys.argv[1:]
    pools = live_pools() if seed_live else offline_pools()
    contract_rows = pools["contracts"]
    idv_rows = pools["idvs"]
    # Rows whose own PIID is a usable search term (not a repeated order number).
    piid_contracts = [r for r in contract_rows if len(r["Award ID"]) > 6]

    cases: list[dict[str, Any]] = []

    def add(endpoint, cid, method, path, body=None, params=None, sort_field=None,
            expect="answer", needs_recent=False, note=None, row=None):
        if row is not None:
            needs_recent = needs_recent or row["_recent"]
        c = {"id": cid, "endpoint": endpoint, "method": method, "path": path,
             "params": params, "body": body, "sort_field": sort_field, "expect": expect,
             "needs_recent": needs_recent}
        if row is not None and row["_unverified"]:
            c["recency_unverified"] = True
        if note:
            c["note"] = note
        cases.append(c)

    SBA = "/api/v2/search/spending_by_award/"

    def sba(cid, award_type="contracts", note=None, expect="answer", **kw):
        body = search_awards_body(award_type, **kw)
        add("search/spending_by_award/", cid, "POST", SBA, body,
            sort_field=body["sort"], expect=expect,
            needs_recent=window_needs_recent(body["filters"]), note=note)

    # ---- search/spending_by_award/ -------------------------------------
    # lookup_piid style exact award_ids (contracts and IDVs field sets)
    for r in piid_contracts[:4]:
        p = r["Award ID"]
        add("search/spending_by_award/", f"sba_piid_contract_{p}", "POST", SBA,
            piid_search_body({"award_ids": [p]}, "contract"), sort_field="Award Amount",
            note="lookup_piid exact pass, contracts", row=r)
    for r in idv_rows[:3]:
        p = r["Award ID"]
        add("search/spending_by_award/", f"sba_piid_idv_{p}", "POST", SBA,
            piid_search_body({"award_ids": [p]}, "idv"), sort_field="Award Amount",
            note="lookup_piid exact pass, IDVs", row=r)
    add("search/spending_by_award/", "sba_piid_0001_contract", "POST", SBA,
        piid_search_body({"award_ids": ["0001"]}, "contract"), sort_field="Award Amount",
        needs_recent=True, note="repeated PIID: many orders share 0001")
    add("search/spending_by_award/", "sba_piid_0001_contract_l100", "POST", SBA,
        piid_search_body({"award_ids": ["0001"]}, "contract", 100), sort_field="Award Amount",
        needs_recent=True)
    add("search/spending_by_award/", "sba_piid_oasis_idv", "POST", SBA,
        piid_search_body({"award_ids": ["GS00Q14OADU108"]}, "idv"), sort_field="Award Amount",
        needs_recent=True, note="IDV PIID, modified after FY2023")
    add("search/spending_by_award/", "sba_piid_none_contract", "POST", SBA,
        piid_search_body({"award_ids": ["ZZ9NOSUCHPIID0"]}, "contract"),
        sort_field="Award Amount", note="non-existent PIID: empty results")
    add("search/spending_by_award/", "sba_piid_fuzzy_kw_N0002410C", "POST", SBA,
        piid_search_body({"keywords": ["N0002410C"]}, "contract"), sort_field="Award Amount",
        needs_recent=True, note="lookup_piid fuzzy fallback (keywords)")
    s10, e10 = fy(2010)
    s12, e12 = fy(2012)
    s15, e15 = fy(2015)
    s19, e19 = fy(2019)
    s23, e23 = fy(2023)
    # keywords
    sba("sba_kw_cybersecurity_fy2015", keywords=["cybersecurity"], start=s15, end=e15)
    sba("sba_kw_phrase_fy2012", keywords=["janitorial services"], start=s12, end=e12,
        limit=5)
    sba("sba_kw_two_words_fy2019", keywords=["helicopter", "maintenance"], start=s19, end=e19,
        date_type="action_date")
    sba("sba_kw_N00024_fy2010", keywords=["N00024"], start=s10, end=e10)
    sba("sba_kw_W91CRB_fy2015_p2", keywords=["W91CRB"], start=s15, end=e15, page=2)
    sba("sba_kw_FA8650_fy2012_asc", keywords=["FA8650"], start=s12, end=e12, order="asc",
        date_type="date_signed")
    sba("sba_kw_idv_software_fy2012", award_type="idvs", keywords=["software"], start=s12,
        end=e12)
    # recipients
    sba("sba_recip_lockheed_fy2012", recipient_name="LOCKHEED MARTIN CORPORATION",
        start=s12, end=e12)
    sba("sba_recip_booz_fy2015_new", recipient_name="BOOZ ALLEN HAMILTON INC", start=s15,
        end=e15, date_type="new_awards_only", limit=100)
    for uei in pools["ueis"][:1]:
        sba(f"sba_recip_uei_{uei}", recipient_uei=uei, start=s10, end=e15)
    # agencies
    sba("sba_agency_dod_navy_fy2010", awarding_agency=DOD, awarding_subagency=NAVY,
        start=s10, end=e10, date_type="new_awards_only")
    sba("sba_agency_dod_army_fy2015_start", awarding_agency=DOD, awarding_subagency=ARMY,
        start=s15, end=e15, sort="Start Date", date_type="new_awards_only")
    sba("sba_agency_va_fy2012_l5", awarding_agency=VA, start=s12, end=e12, limit=5)
    sba("sba_agency_gsa_idv_fy2015", award_type="idvs", awarding_agency=GSA, start=s15,
        end=e15, date_type="date_signed")
    sba("sba_agency_hhs_fy2019_p2", awarding_agency=HHS, start=s19, end=e19, page=2,
        date_type="action_date")
    sba("sba_agency_mismatch_va_navy", awarding_agency=VA, awarding_subagency=NAVY,
        start=s12, end=e12, note="mismatched pair: zero results")
    sba("sba_funding_dod_fy2015", funding_agency=DOD, start=s15, end=e15, amount_min=1e7)
    # naics / psc / set-aside / pricing / state / amounts
    sba("sba_naics_541512_fy2015", naics_codes=["541512"], start=s15, end=e15)
    sba("sba_psc_R425_fy2012_asc", psc_codes=["R425"], start=s12, end=e12, order="asc",
        amount_min=1e6)
    sba("sba_setaside_8A_fy2019", set_aside=["8A"], start=s19, end=e19,
        date_type="new_awards_only")
    sba("sba_setaside_sdvosb_va_fy2012", awarding_agency=VA, set_aside=["SDVOSBC"],
        start=s12, end=e12)
    sba("sba_pricing_T&M_fy2015", pricing=["Y"], start=s15, end=e15, limit=100)
    sba("sba_extent_sole_fy2010", extent=["C"], awarding_agency=DOD, start=s10, end=e10)
    sba("sba_pop_MD_fy2012", pop_state="MD", start=s12, end=e12)
    sba("sba_amount_band_fy2019_asc", amount_min=1e6, amount_max=2e6, start=s19, end=e19,
        order="asc", date_type="new_awards_only")
    sba("sba_fy2023_dates", awarding_agency=DOD, awarding_subagency=AF, start=s23, end=e23,
        sort="Start Date", order="asc", date_type="date_signed")
    sba("sba_multi_year_window", awarding_agency=GSA, start=s10, end=e15, limit=100)
    sba("sba_idv_dod_fy2009_new", award_type="idvs", awarding_agency=DOD, start=fy(2009)[0],
        end=fy(2009)[1], date_type="new_awards_only", sort="Start Date")
    sba("sba_needs_recent_fy2025", awarding_agency=GSA, start=fy(2025)[0], end=fy(2025)[1],
        note="FY2025 window")
    # fallbacks (copy should pass)
    sba("sba_grants_pass", award_type="grants", expect="pass", awarding_agency=HHS,
        start=s19, end=e19, note="grant award types")
    sba("sba_grants_program_pass", award_type="grants", expect="pass",
        program_numbers=["93.778"], start=s19, end=e19, note="program_numbers")
    sba("sba_defc_pass", expect="pass", def_codes=["L", "M", "N"], start=fy(2021)[0],
        end=fy(2021)[1], note="def_codes")

    # ---- search/spending_by_award_count/ -------------------------------
    CNT = "/api/v2/search/spending_by_award_count/"

    def cnt(cid, expect="answer", note=None, **kw):
        f = filters(**kw)
        add("search/spending_by_award_count/", cid, "POST", CNT, {"filters": f},
            expect=expect, needs_recent=window_needs_recent(f), note=note)

    for r in piid_contracts[:4] + idv_rows[:2]:
        p = r["Award ID"]
        add("search/spending_by_award_count/", f"cnt_piid_{p}", "POST", CNT,
            {"filters": {"award_ids": [p]}}, note="lookup_piid count call", row=r)
    add("search/spending_by_award_count/", "cnt_piid_0001", "POST", CNT,
        {"filters": {"award_ids": ["0001"]}}, needs_recent=True)
    add("search/spending_by_award_count/", "cnt_piid_oasis", "POST", CNT,
        {"filters": {"award_ids": ["GS00Q14OADU108"]}}, needs_recent=True)
    add("search/spending_by_award_count/", "cnt_piid_none", "POST", CNT,
        {"filters": {"award_ids": ["ZZ9NOSUCHPIID0"]}})
    cnt("cnt_pricing_J_fy2010", pricing=["J"], start=s10, end=e10)
    cnt("cnt_pricing_Y_dod_fy2015", pricing=["Y"], awarding_agency=DOD, start=s15, end=e15)
    cnt("cnt_pricing_U_fy2019_new", pricing=["U"], start=s19, end=e19,
        date_type="new_awards_only")
    cnt("cnt_setaside_8A_fy2012", set_aside=["8A"], start=s12, end=e12)
    cnt("cnt_setaside_SBA_va_fy2015", set_aside=["SBA"], awarding_agency=VA, start=s15,
        end=e15, date_type="action_date")
    cnt("cnt_setaside_WOSB_fy2019", set_aside=["WOSB"], start=s19, end=e19,
        date_type="date_signed")
    cnt("cnt_extent_A_fy2012", extent=["A"], start=s12, end=e12)
    cnt("cnt_extent_C_navy_fy2010", extent=["C"], awarding_agency=DOD,
        awarding_subagency=NAVY, start=s10, end=e10)
    cnt("cnt_psc_D302_fy2015", psc_codes=["D302"], start=s15, end=e15)
    cnt("cnt_psc_R4_gsa_fy2012", psc_codes=["R408"], awarding_agency=GSA, start=s12, end=e12)
    cnt("cnt_naics_541330_fy2019", naics_codes=["541330"], start=s19, end=e19)
    cnt("cnt_naics_336411_dod_fy2010", naics_codes=["336411"], awarding_agency=DOD,
        start=s10, end=e10, date_type="new_awards_only")
    cnt("cnt_pricing_amount_fy2015", pricing=["J"], amount_min=1e6, amount_max=1e7,
        start=s15, end=e15)
    cnt("cnt_extent_pop_TX_fy2012", extent=["D"], pop_state="TX", start=s12, end=e12)
    cnt("cnt_pricing_fy2023", pricing=["J", "K"], start=s23, end=e23)
    cnt("cnt_setaside_hubzone_fy2010_2015", set_aside=["HZC"], start=s10, end=e15)
    cnt("cnt_psc_naics_combo_fy2019", psc_codes=["R499"], naics_codes=["541611"],
        start=s19, end=e19)
    cnt("cnt_pricing_kw_fy2015", pricing=["Y"], keywords=["engineering"], start=s15, end=e15)
    cnt("cnt_extent_fy2025", extent=["A"], start=fy(2025)[0], end=fy(2025)[1])
    cnt("cnt_kw_only_pass", keywords=["broadband"], start=s19, end=e19, expect="pass",
        note="keywords alone also counts grants/loans")
    cnt("cnt_program_pass", program_numbers=["93.778"], start=s19, end=e19, expect="pass")
    cnt("cnt_agency_only_pass", awarding_agency=HHS, start=s12, end=e12, expect="pass",
        note="agency alone also counts assistance")

    # ---- transactions/ --------------------------------------------------
    TX = "/api/v2/transactions/"
    tx_pool = list(contract_rows)[:24] + list(idv_rows)[:4]
    for n, r in enumerate(tx_pool[:28]):
        gid = r["generated_internal_id"]
        order = "asc" if n % 2 == 0 else "desc"
        limit, page = (100, 1) if n % 5 else (5, 2)
        add("transactions/", f"tx_{gid}_{order}_p{page}", "POST", TX,
            {"award_id": gid, "limit": limit, "page": page, "sort": "action_date",
             "order": order}, sort_field="action_date", row=r)
    add("transactions/", "tx_oasis_idv", "POST", TX,
        {"award_id": "CONT_IDV_GS00Q14OADU108_4732", "limit": 100, "page": 1,
         "sort": "action_date", "order": "asc"}, sort_field="action_date", needs_recent=True)
    add("transactions/", "tx_numeric_id_pass", "POST", TX,
        {"award_id": "188781950", "limit": 100, "page": 1, "sort": "action_date",
         "order": "asc"}, sort_field="action_date", expect="pass", note="numeric award id")
    add("transactions/", "tx_asst_pass", "POST", TX,
        {"award_id": "ASST_NON_FL-2021-064_069", "limit": 100, "page": 1,
         "sort": "action_date", "order": "asc"}, sort_field="action_date", expect="pass",
        note="ASST_ id")

    # ---- idvs/awards/ and idvs/activity/ -------------------------------
    IA, ACT = "/api/v2/idvs/awards/", "/api/v2/idvs/activity/"
    oasis = "CONT_IDV_GS00Q14OADU108_4732"
    idv_pool = [r for r in idv_rows if r["generated_internal_id"] != oasis]
    for t in ("child_awards", "child_idvs", "grandchild_awards"):
        add("idvs/awards/", f"ia_oasis_{t}", "POST", IA,
            {"award_id": oasis, "type": t, "limit": 50, "page": 1,
             "sort": "period_of_performance_start_date", "order": "desc"},
            sort_field="period_of_performance_start_date", needs_recent=True)
    add("idvs/awards/", "ia_oasis_child_awards_p2_asc", "POST", IA,
        {"award_id": oasis, "type": "child_awards", "limit": 50, "page": 2,
         "sort": "period_of_performance_start_date", "order": "asc"},
        sort_field="period_of_performance_start_date", needs_recent=True)
    types = ["child_awards", "child_idvs", "grandchild_awards"]
    n = 0
    for r in idv_pool:
        for t in types:
            gid = r["generated_internal_id"]
            order = "desc" if n % 2 == 0 else "asc"
            n += 1
            add("idvs/awards/", f"ia_{gid}_{t}_{order}", "POST", IA,
                {"award_id": gid, "type": t, "limit": 50, "page": 1,
                 "sort": "period_of_performance_start_date", "order": order},
                sort_field="period_of_performance_start_date", row=r,
                note="children may be modified after FY2023 even when the IDV is not")
            if n >= 27:
                break
        if n >= 27:
            break
    add("idvs/awards/", "ia_numeric_pass", "POST", IA,
        {"award_id": "188781950", "type": "child_awards", "limit": 50, "page": 1,
         "sort": "period_of_performance_start_date", "order": "desc"},
        sort_field="period_of_performance_start_date", expect="pass")
    add("idvs/activity/", "act_oasis", "POST", ACT,
        {"award_id": oasis, "hide_edge_cases": False, "limit": 25, "page": 1},
        sort_field="obligated_amount", needs_recent=True)
    add("idvs/activity/", "act_oasis_p2_hide", "POST", ACT,
        {"award_id": oasis, "hide_edge_cases": True, "limit": 25, "page": 2},
        sort_field="obligated_amount", needs_recent=True)
    for r in idv_pool:
        gid = r["generated_internal_id"]
        for hide, limit, page in ((False, 25, 1), (True, 100, 1), (False, 5, 2)):
            add("idvs/activity/", f"act_{gid}_{'hide' if hide else 'all'}_l{limit}_p{page}",
                "POST", ACT,
                {"award_id": gid, "hide_edge_cases": hide, "limit": limit, "page": page},
                sort_field="obligated_amount", row=r)
    add("idvs/activity/", "act_numeric_pass", "POST", ACT,
        {"award_id": "188781950", "hide_edge_cases": False, "limit": 25, "page": 1},
        sort_field="obligated_amount", expect="pass")

    # ---- search/spending_by_transaction/ --------------------------------
    SBT = "/api/v2/search/spending_by_transaction/"

    def sbt(cid, award_type="contracts", sort="Action Date", order="desc", limit=25,
            page=1, expect="answer", note=None, **kw):
        f = filters(award_type_codes=GROUPS[award_type], **kw)
        fields = list(TX_FIELDS)
        if sort not in fields:
            fields.append(sort)
        add("search/spending_by_transaction/", cid, "POST", SBT,
            {"filters": f, "fields": fields, "sort": sort, "order": order, "limit": limit,
             "page": page}, sort_field=sort, expect=expect,
            needs_recent=window_needs_recent(f), note=note)

    for uei in pools["ueis"][:6]:
        sbt(f"sbt_uei_{uei}_fy2010_2015", recipient_uei=uei, start=s10, end=e15)
    sbt("sbt_dod_fy2010", awarding_agency=DOD, start=s10, end=e10)
    sbt("sbt_dod_fy2010_asc", awarding_agency=DOD, start=s10, end=e10, order="asc")
    sbt("sbt_va_fy2012_amount", awarding_agency=VA, start=s12, end=e12,
        sort="Transaction Amount")
    sbt("sbt_va_fy2012_amount_asc", awarding_agency=VA, start=s12, end=e12,
        sort="Transaction Amount", order="asc", limit=100)
    sbt("sbt_gsa_fy2015_p2", awarding_agency=GSA, start=s15, end=e15, page=2)
    sbt("sbt_hhs_fy2019_l5", awarding_agency=HHS, start=s19, end=e19, limit=5)
    sbt("sbt_kw_N00024_fy2012", keywords=["N00024"], start=s12, end=e12)
    sbt("sbt_kw_cyber_fy2015", keywords=["cybersecurity"], start=s15, end=e15,
        sort="Transaction Amount")
    sbt("sbt_naics_541512_fy2019", naics_codes=["541512"], start=s19, end=e19)
    sbt("sbt_psc_D302_fy2012", psc_codes=["D302"], start=s12, end=e12, limit=100)
    sbt("sbt_setaside_8A_fy2015", set_aside=["8A"], start=s15, end=e15)
    sbt("sbt_amount_band_fy2012", amount_min=1e6, amount_max=5e6, start=s12, end=e12)
    sbt("sbt_funding_dod_fy2015", funding_agency=DOD, start=s15, end=e15)
    sbt("sbt_idvs_gsa_fy2012", award_type="idvs", awarding_agency=GSA, start=s12, end=e12)
    sbt("sbt_idvs_dod_fy2009_amount", award_type="idvs", awarding_agency=DOD,
        start=fy(2009)[0], end=fy(2009)[1], sort="Transaction Amount")
    sbt("sbt_fy2023", awarding_agency=VA, start=s23, end=e23)
    sbt("sbt_mod_sort_fy2015", awarding_agency=GSA, start=s15, end=e15, sort="Mod",
        order="asc")
    sbt("sbt_award_id_sort_fy2012", keywords=["FA8650"], start=s12, end=e12,
        sort="Award ID")
    sbt("sbt_recip_sort_fy2010", awarding_agency=VA, start=s10, end=e10,
        sort="Recipient Name", order="asc")
    sbt("sbt_month_window", awarding_agency=DOD, start="2016-03-01", end="2016-03-31",
        limit=100)
    sbt("sbt_window_fy2025", awarding_agency=GSA, start=fy(2025)[0], end=fy(2025)[1])
    sbt("sbt_grants_pass", award_type="grants", awarding_agency=HHS, start=s19, end=e19,
        expect="pass")
    sbt("sbt_program_pass", award_type="grants", program_numbers=["10.551"], start=s19,
        end=e19, expect="pass")
    sbt("sbt_defc_pass", def_codes=["L", "M", "N"], start=fy(2021)[0], end=fy(2021)[1],
        expect="pass")

    # ---- search/spending_over_time/ -------------------------------------
    SOT = "/api/v2/search/spending_over_time/"

    def sot(cid, group="fiscal_year", award_type="contracts", expect="answer", note=None,
            **kw):
        f = filters(award_type_codes=GROUPS[award_type] if award_type else None, **kw)
        add("search/spending_over_time/", cid, "POST", SOT, {"group": group, "filters": f},
            expect=expect, needs_recent=window_needs_recent(f), note=note)

    for g in ("fiscal_year", "quarter", "month"):
        sot(f"sot_dod_fy2008_2023_{g}", g, awarding_agency=DOD, start=fy(2008)[0], end=e23)
        sot(f"sot_va_fy2012_{g}", g, awarding_agency=VA, start=s12, end=e12)
        sot(f"sot_navy_fy2015_{g}", g, awarding_agency=DOD, awarding_subagency=NAVY,
            start=s15, end=e15)
        sot(f"sot_kw_cyber_fy2019_{g}", g, keywords=["cybersecurity"], start=s19, end=e19)
        sot(f"sot_naics_541512_{g}", g, naics_codes=["541512"], start=s10, end=e15)
        sot(f"sot_pricing_Y_{g}", g, pricing=["Y"], start=s15, end=e19)
        sot(f"sot_idvs_gsa_{g}", g, award_type="idvs", awarding_agency=GSA, start=s12, end=e15)
    sot("sot_psc_D302_new", psc_codes=["D302"], start=s15, end=e15,
        date_type="new_awards_only")
    sot("sot_hhs_date_signed", "quarter", awarding_agency=HHS, start=s19, end=e19,
        date_type="date_signed")
    sot("sot_extent_C_action", "month", extent=["C"], start=s12, end=e12,
        date_type="action_date")
    sot("sot_recip_lockheed", recipient_name="LOCKHEED MARTIN CORPORATION", start=s10,
        end=e23)
    sot("sot_funding_dod", "quarter", funding_agency=DOD, start=s15, end=e15)
    sot("sot_fy2024_2025", awarding_agency=GSA, start=fy(2024)[0], end=fy(2025)[1])
    sot("sot_grants_pass", award_type="grants", awarding_agency=HHS, start=s19, end=e19,
        expect="pass")
    sot("sot_no_type_pass", award_type=None, awarding_agency=VA, start=s12, end=e12,
        expect="pass", note="no award_type: includes assistance")

    # ---- search/spending_by_category/{...}/ -----------------------------
    def sbc(cat, cid, award_type="contracts", limit=10, page=1, expect="answer", **kw):
        f = filters(award_type_codes=GROUPS[award_type] if award_type else None, **kw)
        add(f"search/spending_by_category/{cat}/", cid, "POST",
            f"/api/v2/search/spending_by_category/{cat}/",
            {"filters": f, "limit": limit, "page": page}, sort_field="amount",
            expect=expect, needs_recent=window_needs_recent(f))

    for cat in ("naics", "psc", "recipient", "awarding_agency", "awarding_subagency",
                "state_territory"):
        sbc(cat, f"sbc_{cat}_dod_fy2010", awarding_agency=DOD, start=s10, end=e10)
        sbc(cat, f"sbc_{cat}_va_fy2012_l25", awarding_agency=VA, start=s12, end=e12, limit=25)
        sbc(cat, f"sbc_{cat}_kw_fy2015_p2", keywords=["software"], start=s15, end=e15, page=2)
        sbc(cat, f"sbc_{cat}_setaside_fy2019", set_aside=["8A"], start=s19, end=e19,
            date_type="new_awards_only")
        sbc(cat, f"sbc_{cat}_idvs_gsa_fy2012", award_type="idvs", awarding_agency=GSA,
            start=s12, end=e12, limit=100)
    sbc("cfda", "sbc_cfda_grants_pass", award_type="grants", awarding_agency=HHS, start=s19,
        end=e19, expect="pass")
    sbc("recipient", "sbc_recipient_grants_pass", award_type="grants", awarding_agency=HHS,
        start=s19, end=e19, expect="pass")

    # ---- awards/last_updated/ -------------------------------------------
    add("awards/last_updated/", "last_updated", "GET", "/api/v2/awards/last_updated/",
        needs_recent=True, note="matches only when the copy is as fresh as live")

    ids_seen = [c["id"] for c in cases]
    dupes = {i for i in ids_seen if ids_seen.count(i) > 1}
    if dupes:
        raise SystemExit(f"duplicate case ids: {sorted(dupes)}")
    out = HERE / "cases.json"
    out.write_text(json.dumps({
        "built": time.strftime("%Y-%m-%d"),
        "copy_through": COPY_THROUGH,
        "note": "Request bodies mirror the usaspending-gov-mcp tools. Rebuild with build_cases.py.",
        "cases": cases,
    }, indent=1) + "\n")
    counts: dict[str, int] = {}
    for c in cases:
        counts[c["endpoint"]] = counts.get(c["endpoint"], 0) + 1
    for k, v in counts.items():
        print(f"{v:4d}  {k}")
    print(f"{len(cases):4d}  total -> {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
