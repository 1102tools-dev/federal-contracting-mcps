#!/usr/bin/env python3
"""Ask the contracts copy and live USAspending the same questions; print every difference.

    compare_live.py --copy-url http://127.0.0.1:8080          the copy's /answer endpoint
    compare_live.py --copy-container mcp-origin-usaspending-copy-1   the same, through docker exec
    compare_live.py --copy-container mcp-origin-usaspending-copy-1 --ssh HOST   from another machine
    compare_live.py --only search_awards,get_award_detail     some tools only
    compare_live.py --list                                    print the queries and stop

About 110 realistic requests, the ones the MCP tools send, across every tool the copy answers (grants and loans
included: those are copy passes unless the assistance copy is on). Each goes to the
copy's /answer and to https://api.usaspending.gov (at least 2 s between live calls). Key fields are compared:
counts, totals, top results in order, award amounts (money to the cent). Where live fixes which rows come back but
not their order (autocomplete_naics, spending_by_transaction) the rows are compared as sets, every field. A copy "pass" (the copy declines and the
tool asks live itself) is not a difference: it is listed and counted.

Live's search index trails live's own award records (audit 2026-12-19: every one of 90 "missing" awards and every
drilled day difference was live's index, not the copy). So totals over many awards may differ by a little: counts
within COUNT_DRIFT, amounts within MONEY_DRIFT are printed as notes, not counted. A day-by-day check (the last
DAY_CHECK_DAYS days, each day's contract total) catches a missing or half-loaded day: a day off by more than
DAY_MISSING is a mismatch.

Exit 0: every answer the copy gave matched live and every check ran. 1: at least one mismatch (each printed as
MISMATCH lines). 2: the copy could not be asked at all, or most live calls failed (nothing was compared). 3: no
mismatch, but some checks could not run (copy errors left after asking them again): not a pass.

A question the copy errors on (a deploy restarting the copy mid-run made 11 on 2026-12-20, and the run still
exited 0) is asked again once at the end, after the copy's /health answers. With --copy-container the container's
start time is read before and after, so a restart during the run is reported (copy_restarted). The result
(mismatched questions by name, error counts, restart) goes to --result-file, which the origin server's alarm reads
so each mismatch is its own problem and a new one alerts while known ones are still open.

Stdlib only. Prints no secrets (it reads none). Run daily on the Origin after the copy sync as the alarm, and by
every audit wave.
"""
from __future__ import annotations

import argparse
import collections
import datetime as dt
import itertools
import json
import os
import shlex
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

LIVE = "https://api.usaspending.gov"
UA = "1102tools-copy-compare/1.0"
LIVE_GAP_SECONDS = 2.0
COUNT_DRIFT = 0.01      # award counts: live's index drift seen up to 0.83% (NAICS 541512, a quarter)
MONEY_DRIFT = 0.0005    # multi-day totals: drift seen up to 0.0014%
DAY_CHECK_DAYS = 150    # days checked one by one, ending DAY_CHECK_LAG days ago: past DoD's ~90-day release lag
                        # (2026-12-19: Aug 11 to Sep 4 DoD actions, $3.4B, were 105-130 days back and unchecked)
DAY_CHECK_LAG = 4       # late filings still land on the newest days
DAY_MISSING = 0.05      # a day off by more than 5%: data missing or extra (lag seen up to 1.2%)
REFETCH_DRIFT = 0.015
# A day where the copy has up to this much MORE than live is live's index missing records (see cmp_day_total).
COPY_EXTRA_MAX = 0.5   # a day off by more than 1.5% is re-fetched (cheap) even when it is not a mismatch
# Days off by more than DAY_MISSING go to this file; the next sync re-fetches them by action date (sync.py
# REFETCH_FILE). USAspending can republish a day's records late with their old last-modified dates (2026-11-10:
# 128 civilian transactions, $159M, after 12-18), which the changed-records export never picks up again.
REFETCH_FILE = "/var/lib/usaspending-copy/refetch_days.json"
# The run's result for the origin server's alarm (deploy/origin/copy-health.py reads it from the copy's data folder).
RESULT_FILE = os.path.join(os.path.dirname(REFETCH_FILE), "compare-last.json")
HEALTHY_WAIT_SECONDS = 300  # before asking errored questions again: how long to wait for the copy's /health
# USAspending's internal numeric ids (internal_id, award id) are in no bulk file: the copy returns null. A known,
# documented gap (callers use generated_internal_id), so not counted unless --strict-ids.
STRICT_IDS = False
CONTRACTS = ["A", "B", "C", "D"]
IDVS = ["IDV_A", "IDV_B", "IDV_B_A", "IDV_B_B", "IDV_B_C", "IDV_C", "IDV_D", "IDV_E"]
SEARCH_FIELDS = ["Award ID", "Recipient Name", "Award Amount", "Total Outlays", "Start Date", "End Date",
                 "generated_internal_id", "Last Modified Date"]
PIID_FIELDS = ["Award ID", "Recipient Name", "Description", "Award Amount", "Start Date", "End Date",
               "Awarding Agency", "Awarding Sub Agency", "generated_internal_id"]
# USAspending's award type groups, F codes included (the copy's assistance.py GROUPS; a test keeps them equal). Most
# grant and loan transactions carry F001-F004 now: without them the grant questions missed most of the money.
GRANTS = ["02", "03", "04", "05", "F001", "F002"]
LOANS = ["07", "08", "F003", "F004"]
DIRECT = ["06", "10", "F006", "F007"]
# The assistance copy's newest last_modified_date (its /health) may trail live's awards last_updated by this many
# days at most; more means the daily check has stopped picking up changes (2026-12-20: 16 days behind, unseen).
ASSIST_FRESH_DAYS = 3
# Grant fields the MCP tools ask for, minus Total Outlays (the copy passes it; see the README).
GRANT_FIELDS = ["Award ID", "Recipient Name", "Recipient UEI", "Description", "Award Amount", "Award Type",
                "Awarding Agency", "Awarding Sub Agency", "Funding Agency", "Start Date", "End Date", "CFDA Number",
                "generated_internal_id", "Last Modified Date"]
LOAN_FIELDS = ["Award ID", "Recipient Name", "Recipient UEI", "Description", "Loan Value", "Subsidy Cost",
               "Awarding Agency", "Awarding Sub Agency", "generated_internal_id", "Last Modified Date"]
ASSISTANCE_BUCKETS = ("Grant_Obligations", "Direct_Obligations", "Loan_Obligations", "Other_Obligations")
ASSISTANCE_COUNTS = ("grants", "loans", "direct_payments", "other")
CONTRACTS_ONLY = "Answered from a copy of USAspending's contract data"
# A parent recipient (Lockheed Martin's UEI, from the MCP server's live tests) and its recipient hash,
# MD5(UPPER('uei-' || uei)) as a UUID (see README).
PARENT_UEI = "CWM4UN76ZQW8"
PARENT_HASH = "d7df489c-5a15-3e1b-e7fa-0e93eb94a166"
TX_FIELDS = ["Action Date", "Mod", "Award ID", "Action Type", "Awarding Agency", "Recipient Name",
             "Transaction Amount", "Transaction Description", "internal_id", "generated_internal_id"]


def _fy_window(today: dt.date) -> tuple[str, str]:
    """The last finished federal fiscal year (Oct 1 - Sep 30)."""
    end_year = today.year if today.month >= 10 else today.year - 1
    return f"{end_year - 1}-10-01", f"{end_year}-09-30"


def _quarter_window(today: dt.date) -> tuple[str, str]:
    """The fiscal quarter that ended at least ~95 days ago (past DoD's 90-day release lag)."""
    d = today - dt.timedelta(days=95)
    q_start_month = ((d.month - 1) // 3) * 3 + 1
    start = dt.date(d.year, q_start_month, 1)
    prev_end = start - dt.timedelta(days=1)
    prev_start = dt.date(prev_end.year, ((prev_end.month - 1) // 3) * 3 + 1, 1)
    return str(prev_start), str(prev_end)


def _search(filters: dict, fields=None, limit=10, sort="Award Amount") -> dict:
    return {"subawards": False, "limit": limit, "page": 1, "sort": sort, "order": "desc", "filters": filters,
            "fields": list(fields or SEARCH_FIELDS)}


def queries(today: dt.date | None = None) -> list[dict]:
    today = today or dt.date.today()
    fy0, fy1 = _fy_window(today)
    q0, q1 = _quarter_window(today)
    fy = [{"start_date": fy0, "end_date": fy1}]
    qtr = [{"start_date": q0, "end_date": q1}]
    va = {"type": "awarding", "tier": "toptier", "name": "Department of Veterans Affairs"}
    dod = {"type": "awarding", "tier": "toptier", "name": "Department of Defense"}
    q: list[dict] = []

    def add(tool, kind, method, path, body=None, name=None):
        q.append({"tool": tool, "kind": kind, "method": method, "path": path, "body": body,
                  "name": name or f"{tool} #{sum(1 for x in q if x['tool'] == tool) + 1}"})

    sba = "/api/v2/search/spending_by_award/"
    add("search_awards", "awards", "POST", sba, _search({"award_type_codes": CONTRACTS,
        "keywords": ["cybersecurity assessment"], "time_period": qtr}), "search_awards keyword phrase, quarter")
    # Audit 2026-12-19: the copy ranked N6523619F3501 first here (matched on a modification's description).
    add("search_awards", "awards", "POST", sba, _search({"award_type_codes": CONTRACTS,
        "keywords": ["cybersecurity assessment"], "time_period": [{"start_date": "2025-10-01",
                                                                   "end_date": "2025-12-31"}]}),
        "search_awards keyword phrase, FY2026 Q1 (audit case)")
    add("search_awards", "awards", "POST", sba, _search({"award_type_codes": CONTRACTS, "naics_codes": ["541512"],
        "time_period": qtr}, limit=20), "search_awards NAICS 541512, quarter, top 20")
    add("search_awards", "awards", "POST", sba, _search({"award_type_codes": CONTRACTS,
        "recipient_search_text": ["BOOZ ALLEN HAMILTON"], "time_period": fy}), "search_awards recipient, FY")
    add("search_awards", "awards", "POST", sba, _search({"award_type_codes": CONTRACTS, "agencies": [va],
        "psc_codes": ["D302"], "time_period": fy}), "search_awards VA + PSC D302, FY")
    add("search_awards", "awards", "POST", sba, _search({"award_type_codes": CONTRACTS, "naics_codes": ["541330"],
        "award_amounts": [{"lower_bound": 10_000_000, "upper_bound": 50_000_000}], "time_period": fy}),
        "search_awards award_amounts 10M-50M, NAICS 541330, FY")
    add("search_awards", "awards", "POST", sba, _search({"award_type_codes": IDVS, "keywords": ["cloud"],
        "time_period": fy}, fields=["Award ID", "Recipient Name", "Award Amount", "Last Date to Order",
                                    "generated_internal_id"]), "search_awards IDVs keyword, FY")
    add("search_awards", "awards", "POST", sba, _search({"award_type_codes": CONTRACTS, "naics_codes": ["541511"],
        "set_aside_type_codes": ["SBA"], "time_period": [{**qtr[0], "date_type": "action_date"}]}),
        "search_awards set-aside SBA, action_date window")
    add("lookup_piid", "awards", "POST", sba, _search({"award_type_codes": CONTRACTS,
        "award_ids": ["N6523623F3039"]}, fields=PIID_FIELDS, limit=5), "lookup_piid contract N6523623F3039")
    add("lookup_piid", "awards", "POST", sba, _search({"award_type_codes": CONTRACTS,
        "award_ids": ["W52P1J20C0005"]}, fields=PIID_FIELDS, limit=5), "lookup_piid contract W52P1J20C0005")
    add("lookup_piid", "awards", "POST", sba, _search({"award_type_codes": IDVS, "award_ids": ["36C10B18D5000"]},
        fields=[f if f != "End Date" else "Last Date to Order" for f in PIID_FIELDS], limit=5),
        "lookup_piid IDV 36C10B18D5000")

    cnt = "/api/v2/search/spending_by_award_count/"
    add("get_award_count", "count", "POST", cnt, {"filters": {"keywords": ["cybersecurity"], "time_period": qtr}},
        "get_award_count keyword, quarter")
    add("get_award_count", "count", "POST", cnt, {"filters": {"naics_codes": ["541512"], "time_period": qtr}},
        "get_award_count NAICS, quarter")
    add("get_award_count", "count", "POST", cnt, {"filters": {"award_ids": ["N6523623F3039", "36C10B18D5000"]}},
        "get_award_count award ids")

    # Award detail (award_detail.py) answers contracts and IDVs once the File C and subaward copies are on; passes
    # otherwise, and for any part it cannot prove. Award types: DoD delivery order under an IDV, DoD definitive
    # contract, VA IDV, GSA order under OASIS and that IDV, HHS definitive contract (services PSC), Interior BPA call,
    # VA BPA under a schedule (IDV with a parent IDV); then a grant, which always goes to live.
    for key in ("CONT_AWD_N6523623F3039_9700_N0017819D7949_9700", "CONT_AWD_W52P1J20C0005_9700_-NONE-_-NONE-",
                "CONT_IDV_36C10B18D5000_3600", "CONT_AWD_47QFCA22F0047_4732_GS00Q14OADU108_4732",
                "CONT_IDV_GS00Q14OADU108_4732", "CONT_AWD_75ACF122C00029_7590_-NONE-_-NONE-",
                "CONT_AWD_140FS223F0011_1448_140F0918A0009_1448", "CONT_IDV_36C25922A0015_3600",
                "ASST_NON_FL-2021-064_069"):  # a grant seen in the MCP's tests
        add("get_award_detail", "detail", "GET", f"/api/v2/awards/{key}/", None, f"get_award_detail {key}")

    # File C (get_award_funding), answered when the File C copy is on (USASPENDING_FILEC_DB); passes otherwise.
    # Awards from the FY2019 sample download (DoD, two rows each), large well-known contracts and a grant; the MCP
    # tool's default sort and order, then other sorts and a second page.
    fund = "/api/v2/awards/funding/"
    for key in ("CONT_AWD_FA810818F0021_9700_FA810817D0006_9700", "CONT_AWD_SPE4A719V0565_9700_-NONE-_-NONE-",
                "CONT_AWD_M6785416C0006_9700_-NONE-_-NONE-", "CONT_AWD_W52P1J20C0005_9700_-NONE-_-NONE-",
                "CONT_AWD_N6523623F3039_9700_N0017819D7949_9700", "CONT_AWD_W912QR25C0022_9700_-NONE-_-NONE-",
                "CONT_AWD_47QFCA22F0047_4732_GS00Q14OADU108_4732", "ASST_NON_FL-2021-064_069"):
        add("get_award_funding", "funding", "POST", fund, {"award_id": key, "limit": 50, "page": 1,
            "sort": "reporting_fiscal_date", "order": "desc"}, f"get_award_funding {key}")
    for sort, order in (("transaction_obligated_amount", "desc"), ("gross_outlay_amount", "asc"),
                        ("federal_account", "asc"), ("object_class", "desc"), ("program_activity", "asc")):
        add("get_award_funding", "funding", "POST", fund, {"award_id": "CONT_AWD_W52P1J20C0005_9700_-NONE-_-NONE-",
            "limit": 10, "page": 1, "sort": sort, "order": order}, f"get_award_funding W52P1J20C0005 by {sort} {order}")
    add("get_award_funding", "funding", "POST", fund, {"award_id": "CONT_AWD_W52P1J20C0005_9700_-NONE-_-NONE-",
        "limit": 5, "page": 2, "sort": "reporting_fiscal_date", "order": "asc"}, "get_award_funding W52P1J20C0005 page 2")

    # Subawards (search_subawards, get_award_subaward_count), answered when the subaward copy is on
    # (USASPENDING_SUBAWARDS_DB); pass otherwise. Large contracts and orders likely to have subcontract reports, with
    # the MCP tool's defaults (amount desc, 25 a page), then every other sort and a second page. "id" is
    # broker_subaward_id, in no file (null in the copy): skipped unless --strict-ids.
    subs = "/api/v2/subawards/"
    sub_keys = ("CONT_AWD_W52P1J20C0005_9700_-NONE-_-NONE-", "CONT_AWD_N6523623F3039_9700_N0017819D7949_9700",
                "CONT_AWD_47QFCA22F0047_4732_GS00Q14OADU108_4732", "CONT_AWD_W912QR25C0022_9700_-NONE-_-NONE-",
                "CONT_IDV_36C10B18D5000_3600")
    for key in sub_keys[:3]:
        add("search_subawards", "exact", "POST", subs, {"award_id": key, "sort": "amount", "order": "desc",
            "limit": 25, "page": 1}, f"search_subawards {key}")
    for sort, order in (("action_date", "desc"), ("subaward_number", "asc"), ("recipient_name", "asc"),
                        ("description", "desc")):
        add("search_subawards", "exact", "POST", subs, {"award_id": sub_keys[0], "sort": sort, "order": order,
            "limit": 10, "page": 1}, f"search_subawards W52P1J20C0005 by {sort} {order}")
    add("search_subawards", "exact", "POST", subs, {"award_id": sub_keys[0], "sort": "amount", "order": "asc",
        "limit": 5, "page": 2}, "search_subawards W52P1J20C0005 page 2")
    for key in sub_keys:
        add("get_award_subaward_count", "exact", "GET", f"/api/v2/awards/count/subaward/{key}/", None,
            f"get_award_subaward_count {key}")

    tx = "/api/v2/transactions/"
    add("get_transactions", "transactions", "POST", tx, {"award_id": "CONT_AWD_N6523619F3501_9700_N0017819D7949_9700",
        "limit": 100, "page": 1, "sort": "action_date", "order": "desc"}, "get_transactions N6523619F3501")
    add("get_transactions", "transactions", "POST", tx, {"award_id": "CONT_AWD_W52P1J20C0005_9700_-NONE-_-NONE-",
        "limit": 50, "page": 1, "sort": "action_date", "order": "desc"}, "get_transactions W52P1J20C0005")

    for idv in ("CONT_IDV_36C10B18D5000_3600", "CONT_IDV_FA862520D3000_9700"):
        add("get_idv_children", "idv_children", "POST", "/api/v2/idvs/awards/", {"award_id": idv,
            "type": "child_awards", "limit": 20, "page": 1, "sort": "period_of_performance_start_date",
            "order": "desc"}, f"get_idv_children {idv}")
        add("get_idv_activity", "idv_activity", "POST", "/api/v2/idvs/activity/", {"award_id": idv,
            "hide_edge_cases": False, "limit": 20, "page": 1}, f"get_idv_activity {idv}")
        add("get_idv_amounts", "idv_amounts", "GET", f"/api/v2/idvs/amounts/{idv}/", None, f"get_idv_amounts {idv}")

    cat = "/api/v2/search/spending_by_category/"
    add("spending_by_category", "category", "POST", cat + "awarding_agency/", {"filters": {
        "award_type_codes": CONTRACTS, "naics_codes": ["541512"], "time_period": fy}, "limit": 10, "page": 1},
        "spending_by_category awarding_agency, NAICS, FY")
    add("spending_by_category", "category", "POST", cat + "naics/", {"filters": {
        "award_type_codes": CONTRACTS, "agencies": [va], "time_period": fy}, "limit": 10, "page": 1},
        "spending_by_category naics, VA, FY")
    add("spending_by_category", "category", "POST", cat + "psc/", {"filters": {
        "award_type_codes": CONTRACTS, "keywords": ["cybersecurity"], "time_period": qtr}, "limit": 10, "page": 1},
        "spending_by_category psc, keyword, quarter")  # the copy passes this shape (server.py)
    add("spending_by_category", "category", "POST", cat + "naics/", {"filters": {
        "award_type_codes": CONTRACTS, "keywords": ["cybersecurity"], "time_period": qtr}, "limit": 10, "page": 1},
        "spending_by_category naics, keyword, quarter")
    # Sub-agency rows carry live's agency-table fields (sub-tier abbreviation as code, ids, top-tier name, slugs);
    # cmp_category compares every field. The copy answers these from agencies.json when it can name every row
    # exactly (server.py _subagency_names), else passes.
    add("spending_by_category", "category", "POST", cat + "awarding_subagency/", {"filters": {
        "award_type_codes": CONTRACTS, "agencies": [dod], "time_period": fy}, "limit": 10, "page": 1},
        "spending_by_category awarding_subagency, DoD, FY")
    add("spending_by_category", "category", "POST", cat + "awarding_subagency/", {"filters": {
        "award_type_codes": CONTRACTS, "naics_codes": ["541512"], "time_period": fy}, "limit": 10, "page": 1},
        "spending_by_category awarding_subagency, NAICS, FY")
    add("spending_by_category", "category", "POST", cat + "funding_subagency/", {"filters": {
        "award_type_codes": CONTRACTS, "agencies": [va], "time_period": fy}, "limit": 10, "page": 1},
        "spending_by_category funding_subagency, VA, FY")
    add("spending_by_category", "category", "POST", cat + "funding_subagency/", {"filters": {
        "award_type_codes": CONTRACTS, "psc_codes": ["D302"], "time_period": qtr}, "limit": 10, "page": 1},
        "spending_by_category funding_subagency, PSC D302, quarter")
    add("spending_by_category", "category", "POST", cat + "awarding_subagency/", {"filters": {
        "award_type_codes": CONTRACTS, "keywords": ["cybersecurity"], "time_period": qtr}, "limit": 10, "page": 1},
        "spending_by_category awarding_subagency, keyword, quarter")

    sot = "/api/v2/search/spending_over_time/"
    add("spending_over_time", "over_time", "POST", sot, {"group": "fiscal_year", "filters": {
        "award_type_codes": CONTRACTS, "naics_codes": ["541512"],
        "time_period": [{"start_date": f"{int(fy0[:4]) - 2}-10-01", "end_date": fy1}]}},
        "spending_over_time FY, NAICS 541512, 3 years")
    add("spending_over_time", "over_time", "POST", sot, {"group": "quarter", "filters": {
        "award_type_codes": CONTRACTS, "agencies": [dod], "psc_codes": ["R425"], "time_period": fy}},
        "spending_over_time quarter, DoD + PSC R425, FY")

    sbt = "/api/v2/search/spending_by_transaction/"

    # Live sorts on the one field with no tie-breaker, so the copy answers only when no tie crosses a page edge (the
    # whole result on one page always qualifies) and the rows are compared as a set (cmp_tx_search). Mostly the tool's
    # own request (TX_FIELDS, Action Date, newest first, 25 rows); narrow ones fit on one page.
    def tx_search(filters, sort="Action Date", limit=25, page=1, order="desc", types=CONTRACTS):
        return {"filters": {"award_type_codes": types, **filters}, "fields": TX_FIELDS, "sort": sort,
                "order": order, "limit": limit, "page": page}
    for filters, extra, name in (
            ({"keywords": ["cybersecurity"], "time_period": qtr}, {"sort": "Transaction Amount", "limit": 10},
             "keyword, quarter, by amount"),
            ({"keywords": ["body armor"], "time_period": fy}, {"sort": "Transaction Amount"}, "keyword phrase, FY, "
             "by amount"),
            ({"keywords": ["sonar dome"], "time_period": fy}, {"limit": 100}, "rare keyword, FY, 100 rows"),
            ({"agencies": [va], "time_period": qtr}, {"sort": "Transaction Amount"}, "VA, quarter, by amount"),
            ({"agencies": [va], "time_period": qtr}, {}, "VA, quarter (action dates tie at the edge: passes)"),
            ({"naics_codes": ["541512"], "time_period": qtr}, {"sort": "Transaction Amount", "page": 2},
             "NAICS 541512, quarter, by amount, page 2"),
            ({"naics_codes": ["336411"], "agencies": [va], "time_period": fy}, {"limit": 100},
             "NAICS 336411 + VA, FY, 100 rows"),
            ({"recipient_search_text": ["BOOZ ALLEN HAMILTON"], "time_period": fy}, {"sort": "Transaction Amount"},
             "recipient, FY, by amount"),
            ({"recipient_search_text": ["ZFN2JJXBLZT3"], "time_period": [{"start_date": "2009-10-01",
                                                                          "end_date": "2015-09-30"}]},
             {"limit": 100}, "recipient UEI, FY2010-FY2015, 100 rows"),
            ({"psc_codes": ["R425"], "agencies": [dod], "time_period": qtr}, {"sort": "Transaction Amount",
                                                                               "order": "asc"},
             "DoD + PSC R425, quarter, smallest first"),
            ({"keywords": ["body armor"], "time_period": fy}, {"order": "asc", "limit": 100},
             "keyword phrase, FY, oldest first, 100 rows")):
        add("spending_by_transaction", "transactions_search", "POST", sbt, tx_search(filters, **extra),
            f"spending_by_transaction {name}")

    # Recipients pass by design (names, levels and locations come from USAspending's SAM-based recipient table);
    # these check the approximate answers (USASPENDING_COPY_INEXACT=recipients) or any future exact ones. Big
    # contractors, a university, a small business, a parent with children; "{id}" / "{uei}" in a path is filled in
    # from live's own recipient search first (see resolve_query), so no hash has to be known in advance.
    rcp = "/api/v2/recipient/"
    for body, name in (({"keyword": "booz allen"}, "booz allen"), ({}, "top contract recipients"),
                       ({"keyword": "lockheed", "sort": "name", "order": "asc"}, "lockheed by name"),
                       ({"keyword": "leidos"}, "leidos"), ({"keyword": PARENT_UEI}, "a UEI"),
                       ({"keyword": "university of michigan", "award_type": "all"}, "university, all types"),
                       ({"keyword": "ad hoc", "award_type": "all"}, "small business, all types"),
                       ({"keyword": "general dynamics", "sort": "uei", "order": "asc", "limit": 25}, "by UEI"),
                       ({"page": 2, "limit": 25}, "top contract recipients page 2")):
        add("search_recipients", "recipients", "POST", rcp, {"limit": 10, "page": 1, "order": "desc", "sort": "amount",
            "award_type": "contracts", **body}, f"search_recipients {name}")
    add("get_recipient_profile", "exact", "GET", f"/api/v2/recipient/{PARENT_HASH}-P/", None,
        "get_recipient_profile parent (Lockheed Martin)")
    for year in ("all", "2025"):
        add("get_recipient_profile", "exact", "GET", f"/api/v2/recipient/{PARENT_HASH}-P/?year={year}", None,
            f"get_recipient_profile parent (Lockheed Martin), year {year}")
    for keyword, level, award_type, who in (("booz allen hamilton", "C", "contracts", "a child (Booz Allen)"),
                                            ("leidos", "P", "contracts", "a parent (Leidos)"),
                                            ("university of michigan", None, "all", "a university"),
                                            ("ad hoc", None, "all", "a small business"),
                                            ("johns hopkins", None, "all", "a university and contractor")):
        add("get_recipient_profile", "exact", "GET", "/api/v2/recipient/{id}/", None,
            f"get_recipient_profile {who}")
        q[-1]["resolve"] = {"keyword": keyword, "level": level, "award_type": award_type}
    add("get_recipient_children", "exact", "GET", f"/api/v2/recipient/children/{PARENT_UEI}/", None,
        "get_recipient_children Lockheed Martin")
    add("get_recipient_children", "exact", "GET", f"/api/v2/recipient/children/{PARENT_UEI}/?year=all", None,
        "get_recipient_children Lockheed Martin, year all")
    for keyword, who in (("leidos", "Leidos"), ("booz allen hamilton", "Booz Allen"),
                         ("general dynamics", "General Dynamics")):
        add("get_recipient_children", "exact", "GET", "/api/v2/recipient/children/{uei}/", None,
            f"get_recipient_children {who}")
        q[-1]["resolve"] = {"keyword": keyword, "level": "P", "award_type": "contracts"}

    ac = "/api/v2/autocomplete/"
    for text in ("HAMILTON BOOZ ALLEN", "lockheed martin", "PENNSYLVANIA DEPARTMENT OF HUMAN SERVICES",
                 "university of michigan", "ad hoc", "leidos", PARENT_UEI):
        add("autocomplete_recipient", "ac_recipient", "POST", ac + "recipient/", {"search_text": text, "limit": 10},
            f"autocomplete_recipient {text!r}")
    # CFDA and glossary: from ref/cfda.json and ref/glossary.json (live's own rows), every field in order.
    for text, limit in (("10.555", 10), ("93.", 10), ("84.063", 10), ("school lunch", 10), ("medicaid", 10),
                        ("highway", 10), ("snap", 10), ("pell", 10), ("disaster", 25), ("education", 500),
                        ("research", 10), ("10.", 500)):
        add("autocomplete_cfda", "exact", "POST", ac + "cfda/", {"search_text": text, "limit": limit},
            f"autocomplete_cfda {text!r} limit {limit}")
    for text, limit in (("obligation", 10), ("award", 10), ("account", 10), ("uei", 10), ("tas", 10),
                        ("outlay", 10), ("contract", 5), ("o", 500), ("federal", 500)):
        add("autocomplete_glossary", "exact", "POST", ac + "glossary/", {"search_text": text, "limit": limit},
            f"autocomplete_glossary {text!r} limit {limit}")
    # PSC: from ref/psc.json "table" (live's whole PSC table, its order as live's answers prove it, and live's
    # answers to the sweep's texts): exact 4-character codes, then every term of the 30-minute speed check at its
    # limit (10), then a few texts outside the sweep (answered only when the table is complete and the order of
    # their rows is proven; otherwise they pass).
    psc_speed = ("IT", "R425", "professional", "D3", "medical", "construction", "R4", "guard", "software", "Y1",
                 "maintenance", "7030", "engineering", "J0", "aircraft", "training", "S2", "fuel", "research", "AJ",
                 "telecommunications", "6515", "furniture", "consulting")
    for text in ("R499", "d302", "AJ11", "AC10", "r425") + psc_speed + ("cyber", "medical equipment", "zzqx"):
        add("autocomplete_psc", "ac_psc", "POST", ac + "psc/", {"search_text": text, "limit": 10},
            f"autocomplete_psc {text!r}")
    add("autocomplete_psc", "ac_psc", "POST", ac + "psc/", {"search_text": "IT", "limit": 100},
        "autocomplete_psc 'IT' limit 100")
    # NAICS: the tool asks for 500 rows (it drops retired codes itself) unless exclude_retired=False, then its own
    # limit. No ORDER BY upstream: the copy answers only when every match fits the limit (else passes), and the rows
    # are compared as a set (cmp_ac_naics). Codes and words, short and long; "research" at 10 is cut (passes).
    for text, limit in (("541512", 500), ("5415", 500), ("54151", 10), ("236", 500), ("92", 500), ("5417", 15),
                        ("engineering", 500), ("software", 500), ("construction", 500), ("oil", 500),
                        ("computer systems design services", 500), ("research", 10)):
        add("autocomplete_naics", "ac_naics", "POST", ac + "naics/", {"search_text": text, "limit": limit},
            f"autocomplete_naics {text!r} limit {limit}")
    # Both agency autocompletes run the same query on the same view; only the flag differs (has_awarding_data /
    # has_funding_data), so the funding questions mirror the awarding ones.
    for kind in ("awarding", "funding"):
        for text in ("veterans", "army", "defense", "health", "office", "navy", "gsa", "fema"):
            add(f"autocomplete_{kind}_agency", "ac_agency", "POST", ac + f"{kind}_agency/",
                {"search_text": text, "limit": 10}, f"autocomplete_{kind}_agency {text!r}")
    add("list_toptier_agencies", "exact", "GET", "/api/v2/references/toptier_agencies/", None,
        "list_toptier_agencies")
    add("awards_last_updated", "last_updated", "GET", "/api/v2/awards/last_updated/", None, "awards_last_updated")

    # Assistance (grants, loans, direct payments, other), answered when the assistance copy is on
    # (USASPENDING_ASSISTANCE_DB). Without it these are copy passes, not differences.
    ed = {"type": "awarding", "tier": "toptier", "name": "Department of Education"}
    hhs = {"type": "awarding", "tier": "toptier", "name": "Department of Health and Human Services"}
    add("search_awards", "awards", "POST", sba, _search({"award_type_codes": GRANTS, "time_period": fy},
        fields=GRANT_FIELDS), "assistance: search_awards grants, FY")
    add("search_awards", "awards", "POST", sba, _search({"award_type_codes": GRANTS, "agencies": [hhs],
        "program_numbers": ["93.310"], "time_period": fy}, fields=GRANT_FIELDS),
        "assistance: search_awards grants, HHS + assistance listing 93.310, FY")
    add("search_awards", "awards", "POST", sba, _search({"award_type_codes": GRANTS,
        "recipient_search_text": ["UNIVERSITY OF MICHIGAN"], "time_period": fy}, fields=GRANT_FIELDS),
        "assistance: search_awards grants, recipient, FY")
    add("search_awards", "awards", "POST", sba, _search({"award_type_codes": LOANS, "time_period": fy},
        fields=LOAN_FIELDS, sort="Loan Value"), "assistance: search_awards loans by loan value, FY")
    add("search_awards", "awards", "POST", sba, _search({"award_type_codes": DIRECT, "agencies": [ed],
        "time_period": fy}, fields=GRANT_FIELDS), "assistance: search_awards direct payments, Education, FY")
    add("get_award_count", "count", "POST", cnt, {"filters": {"time_period": fy}},
        "assistance: get_award_count every type, FY")
    add("get_award_count", "count", "POST", cnt, {"filters": {"program_numbers": ["84.063"], "time_period": fy}},
        "assistance: get_award_count assistance listing 84.063, FY")
    add("get_award_count", "count", "POST", cnt, {"filters": {"agencies": [hhs], "time_period": qtr}},
        "assistance: get_award_count HHS, quarter")
    add("spending_over_time", "over_time", "POST", sot, {"group": "fiscal_year", "filters": {
        "award_type_codes": GRANTS, "time_period": [{"start_date": f"{int(fy0[:4]) - 2}-10-01", "end_date": fy1}]}},
        "assistance: spending_over_time grants, 3 years")
    add("spending_over_time", "over_time", "POST", sot, {"group": "quarter", "filters": {
        "award_type_codes": LOANS, "time_period": fy}}, "assistance: spending_over_time loans by quarter, FY")
    add("spending_over_time", "over_time", "POST", sot, {"group": "month", "filters": {
        "award_type_codes": GRANTS + DIRECT, "agencies": [ed], "time_period": fy}},
        "assistance: spending_over_time grants + direct payments, Education, by month, FY")
    add("spending_over_time", "over_time", "POST", sot, {"group": "fiscal_year", "filters": {"time_period": fy}},
        "assistance: spending_over_time every type, FY")
    add("spending_by_category", "category", "POST", cat + "awarding_agency/", {"filters": {
        "award_type_codes": GRANTS, "time_period": fy}, "limit": 10, "page": 1},
        "assistance: spending_by_category awarding_agency, grants, FY")
    add("spending_by_category", "category", "POST", cat + "awarding_subagency/", {"filters": {
        "award_type_codes": LOANS, "time_period": fy}, "limit": 10, "page": 1},
        "assistance: spending_by_category awarding_subagency, loans, FY")
    add("spending_by_category", "category", "POST", cat + "funding_agency/", {"filters": {"time_period": fy},
        "limit": 10, "page": 1}, "assistance: spending_by_category funding_agency, every type, FY")
    # Copy-only: the assistance copy's newest last_modified_date against live's last_updated (the awards_last_updated
    # answer above; no extra live call unless that question was left out).
    q.append({"tool": "search_awards", "kind": "freshness", "method": "GET", "path": "/health", "body": None,
              "name": "assistance: freshness (newest last_modified_date vs live last_updated)"})
    for i in range(DAY_CHECK_LAG, DAY_CHECK_LAG + DAY_CHECK_DAYS):
        day = (today - dt.timedelta(days=i)).isoformat()
        add("spending_over_time", "day_total", "POST", sot, {"group": "fiscal_year", "filters": {
            "award_type_codes": CONTRACTS, "time_period": [{"start_date": day, "end_date": day}]}},
            f"day total {day}")
    return q


# ---------------------------------------------------------------------------
# Comparison: each returns a list of differences (empty = same).
# ---------------------------------------------------------------------------

def money_eq(a, b) -> bool:
    if a is None or b is None:
        return a is None and b is None
    try:
        return abs(float(a) - float(b)) <= 0.011
    except (TypeError, ValueError):
        return a == b


def drift_ok(a, b, rel: float, floor: float = 0.011) -> bool:
    """True when a and b differ by no more than `rel` of the larger (or `floor`): live's search-index drift."""
    try:
        a, b = float(a), float(b)
    except (TypeError, ValueError):
        return False
    return abs(a - b) <= max(floor, rel * max(abs(a), abs(b)))


def _diff_fields(label: str, live: dict, copy: dict, money=(), exact=()) -> list[str]:
    out = []
    for k in money:
        if not money_eq(live.get(k), copy.get(k)):
            out.append(f"{label}{k}: live {live.get(k)!r} copy {copy.get(k)!r}")
    for k in exact:
        if live.get(k) != copy.get(k):
            out.append(f"{label}{k}: live {live.get(k)!r} copy {copy.get(k)!r}")
    return out


def _rows(live: dict, copy: dict, key: str = "results") -> tuple[list, list]:
    return list(live.get(key) or []), list(copy.get(key) or [])


def cmp_awards(live: dict, copy: dict) -> list[str]:
    lr, cr = _rows(live, copy)
    out = []
    lid = [r.get("generated_internal_id") for r in lr]
    cid = [r.get("generated_internal_id") for r in cr]
    if lid != cid:
        out.append(f"results: live {lid} copy {cid}")
    byid = {r.get("generated_internal_id"): r for r in cr}
    for r in lr:
        c = byid.get(r.get("generated_internal_id"))
        if c is not None:
            out += _diff_fields(f"{r.get('Award ID')} ", r, c, money=("Award Amount", "Loan Value", "Subsidy Cost"),
                                exact=("Recipient Name",))
            if STRICT_IDS and isinstance(r.get("internal_id"), int) and not isinstance(c.get("internal_id"), int):
                out.append(f"{r.get('Award ID')} internal_id: live {r.get('internal_id')} copy {c.get('internal_id')}")
    lh = (live.get("page_metadata") or {}).get("hasNext")
    ch = (copy.get("page_metadata") or {}).get("hasNext")
    if lh != ch:
        out.append(f"hasNext: live {lh} copy {ch}")
    return out


def _contracts_only(copy: dict) -> bool:
    """The copy answered for contracts and IDVs only (no assistance copy): its assistance figures are not compared."""
    return any(str(m).startswith(CONTRACTS_ONLY) for m in copy.get("messages") or [])


def cmp_count(live: dict, copy: dict) -> list[str]:
    l, c = live.get("results") or {}, copy.get("results") or {}
    out = []
    for k in ("contracts", "idvs") + (() if _contracts_only(copy) else ASSISTANCE_COUNTS):
        if l.get(k) != c.get(k):
            drift = drift_ok(l.get(k), c.get(k), COUNT_DRIFT, floor=2)
            out.append(f"{'note: ' if drift else ''}{k}: live {l.get(k)} copy {c.get(k)}"
                       + (" (within live's index drift)" if drift else ""))
    return out


NUMERIC_IDS = ("id", "award_id", "internal_id")  # USAspending's internal ids: in no bulk file (see STRICT_IDS)


def deep_diff(live, copy, path: str = "") -> list[str]:
    """Every place two JSON answers differ: values, list lengths and order, missing or extra keys. Money and other
    numbers within a cent are equal; numeric internal ids are skipped unless --strict-ids."""
    if isinstance(live, dict) and isinstance(copy, dict):
        out = []
        for k in list(live) + [k for k in copy if k not in live]:
            p = f"{path}.{k}" if path else str(k)
            if k not in copy or k not in live:
                out.append(f"{p}: {'only live' if k in live else 'only copy'}")
            elif not STRICT_IDS and k in NUMERIC_IDS and (isinstance(live[k], int) or isinstance(copy[k], int)) \
                    and (live[k] is None or copy[k] is None):
                continue
            else:
                out += deep_diff(live[k], copy[k], p)
        return out
    if isinstance(live, list) and isinstance(copy, list):
        out = [] if len(live) == len(copy) else [f"{path or 'answer'}: live {len(live)} rows copy {len(copy)}"]
        for i, (a, b) in enumerate(zip(live, copy)):
            out += deep_diff(a, b, f"{path}[{i}]")
        return out
    num = (int, float)
    if isinstance(live, num) and isinstance(copy, num) and not isinstance(live, bool) and not isinstance(copy, bool):
        return [] if abs(live - copy) <= 0.011 else [f"{path}: live {live!r} copy {copy!r}"]
    return [] if live == copy else [f"{path}: live {live!r} copy {copy!r}"]


def cmp_exact(live: dict, copy: dict) -> list[str]:
    """The whole answer, field by field (reference lists, award detail, recipient pages the copy would answer)."""
    return deep_diff(live, copy)


def cmp_detail(live: dict, copy: dict) -> list[str]:
    """Award detail, every field: what the tool returns. (Before 2026-12-19 only a handful of fields were compared,
    which hid the File C, subaward and business-category differences.)"""
    return deep_diff(live, copy)


FUNDING_IDS = ("funding_agency_id", "funding_toptier_agency_id", "awarding_agency_id", "awarding_toptier_agency_id")


def cmp_funding(live: dict, copy: dict) -> list[str]:
    """get_award_funding, every field in order. USAspending's internal agency ids are in no file (null in the copy):
    skipped unless --strict-ids."""
    if not STRICT_IDS:
        def strip(ans):
            if not isinstance(ans, dict):
                return ans
            rows = [{k: v for k, v in r.items() if k not in FUNDING_IDS} if isinstance(r, dict) else r
                    for r in ans.get("results") or []]
            return {**ans, "results": rows}
        live, copy = strip(live), strip(copy)
    return deep_diff(live, copy)


def cmp_transactions(live: dict, copy: dict) -> list[str]:
    lr, cr = _rows(live, copy)

    def key(r):
        return (r.get("action_date"), r.get("modification_number"), round(float(r.get("federal_action_obligation")
                                                                                or 0), 2))
    lk, ck = sorted(map(key, lr), key=str), sorted(map(key, cr), key=str)
    out = []
    if len(lr) != len(cr):
        out.append(f"rows: live {len(lr)} copy {len(cr)}")
    missing = [k for k in lk if k not in ck][:5]
    extra = [k for k in ck if k not in lk][:5]
    if missing:
        out.append(f"only live: {missing}")
    if extra:
        out.append(f"only copy: {extra}")
    return out


def cmp_idv_children(live: dict, copy: dict) -> list[str]:
    lr, cr = _rows(live, copy)
    out = []
    lid = [r.get("generated_unique_award_id") for r in lr]
    cid = [r.get("generated_unique_award_id") for r in cr]
    if lid != cid:
        out.append(f"results: live {lid[:10]} copy {cid[:10]}")
    byid = {r.get("generated_unique_award_id"): r for r in cr}
    for r in lr:
        c = byid.get(r.get("generated_unique_award_id"))
        if c is not None:
            out += _diff_fields(f"{r.get('piid')} ", r, c, money=("obligated_amount",))
    return out


def cmp_idv_activity(live: dict, copy: dict) -> list[str]:
    lr, cr = _rows(live, copy)
    out = []
    lt = (live.get("page_metadata") or {}).get("total")
    ct = (copy.get("page_metadata") or {}).get("total")
    if lt != ct:
        out.append(f"page_metadata.total: live {lt} copy {ct}")
    lid = [r.get("generated_unique_award_id") for r in lr]
    cid = [r.get("generated_unique_award_id") for r in cr]
    if lid != cid:
        out.append(f"results: live {lid[:10]} copy {cid[:10]}")
    byid = {r.get("generated_unique_award_id"): r for r in cr}
    for r in lr:
        c = byid.get(r.get("generated_unique_award_id"))
        if c is not None:
            out += _diff_fields(f"{r.get('piid')} ", r, c, money=("obligated_amount", "awarded_amount"))
    return out


def cmp_idv_amounts(live: dict, copy: dict) -> list[str]:
    return _diff_fields("", live, copy,
                        money=("child_award_total_obligation", "child_award_base_and_all_options_value",
                               "child_award_base_exercised_options_val", "grandchild_award_total_obligation",
                               "grandchild_award_base_and_all_options_value",
                               "grandchild_award_base_exercised_options_val"),
                        exact=("child_idv_count", "child_award_count", "grandchild_award_count"))


def cmp_category(live: dict, copy: dict) -> list[str]:
    if _contracts_only(copy):  # every type asked for, answered for contracts only by design
        return ["note: contracts-only answer (no assistance copy); not compared"]
    lr, cr = _rows(live, copy)
    out = []
    lk = [(r.get("code"), r.get("name")) for r in lr]
    ck = [(r.get("code"), r.get("name")) for r in cr]
    if lk != ck:
        # The differing rows with amounts first: a long line gets cut in the log, and the full lists alone did not
        # show which rows moved (2026-12-20).
        diff = [f"#{i + 1} live {r and (r.get('code'), r.get('amount'))} copy {c and (c.get('code'), c.get('amount'))}"
                for i, (r, c) in enumerate(itertools.zip_longest(lr, cr))
                if (r and (r.get("code"), r.get("name"))) != (c and (c.get("code"), c.get("name")))]
        out.append(f"results differ at {'; '.join(diff)}")
        out.append(f"results: live {lk} copy {ck}")
    for a, b in zip(lr, cr):
        if (a.get("code"), a.get("name")) != (b.get("code"), b.get("name")):
            continue
        label = a.get("code") or a.get("name")
        # Every other field of the row (ids, abbreviations, top-tier names, slugs, outlays): a sub-agency row whose
        # code, ids and slugs were missing went unseen when only code, name and amount were compared.
        rest = [k for k in dict.fromkeys(list(a) + list(b)) if k != "amount"]
        out += [f"{label} {d}" for d in deep_diff({k: a[k] for k in rest if k in a}, {k: b[k] for k in rest if k in b})]
        if not money_eq(a.get("amount"), b.get("amount")):
            drift = drift_ok(a.get("amount"), b.get("amount"), MONEY_DRIFT)
            out.append(f"{'note: ' if drift else ''}{label} amount: live {a.get('amount')} "
                       f"copy {b.get('amount')}" + (" (within live's index drift)" if drift else ""))
    return out


def cmp_over_time(live: dict, copy: dict) -> list[str]:
    def period(r):
        tp = r.get("time_period") or {}
        return (tp.get("fiscal_year"), tp.get("quarter"), tp.get("month"))
    lr, cr = _rows(live, copy)
    lm = {period(r): r for r in lr}
    cm = {period(r): r for r in cr}
    out = []
    if sorted(lm, key=str) != sorted(cm, key=str):
        out.append(f"periods: live {sorted(lm, key=str)} copy {sorted(cm, key=str)}")
    for p, r in lm.items():
        c = cm.get(p)
        if c is not None:
            # A contracts-only answer's total leaves assistance out by design (said in its messages).
            keys = ("Contract_Obligations", "Idv_Obligations") if _contracts_only(copy) else \
                ("aggregated_amount", "Contract_Obligations", "Idv_Obligations", *ASSISTANCE_BUCKETS)
            for k in keys:
                if k in r and not money_eq(r.get(k), c.get(k)):
                    drift = drift_ok(r.get(k), c.get(k), MONEY_DRIFT)
                    out.append(f"{'note: ' if drift else ''}{p} {k}: live {r.get(k)} copy {c.get(k)}"
                               + (" (within live's index drift)" if drift else ""))
    return out


def cmp_day_total(live: dict, copy: dict) -> list[str]:
    """One day's contract obligations. Off by more than DAY_MISSING: the copy is missing (or doubled) part of the
    day. Smaller differences are live's index drift (a note)."""
    la = sum(float(r.get("aggregated_amount") or 0) for r in live.get("results") or [])
    ca = sum(float(r.get("aggregated_amount") or 0) for r in copy.get("results") or [])
    if money_eq(la, ca):
        return []
    if drift_ok(la, ca, REFETCH_DRIFT, floor=1000.0):
        return [f"note: total: live {la:.2f} copy {ca:.2f} (within live's index drift)"]
    if drift_ok(la, ca, DAY_MISSING, floor=1000.0):
        return [f"note: refetch: total: live {la:.2f} copy {ca:.2f} (more than {REFETCH_DRIFT:.1%} apart; queued for "
                f"the next sync)"]
    if la < ca <= la * (1 + COPY_EXTRA_MAX):
        # FPDS spot checks (2026-12-19) found the copy's extra on such days were real contract actions that
        # live's search index lacks; the copy is right, so this is a note, not an alarm. A doubled load
        # (copy ~2x live) is still a mismatch.
        return [f"note: total: live {la:.2f} copy {ca:.2f} (copy has more; live's index is missing records)"]
    return [f"total: live {la:.2f} copy {ca:.2f} (more than {DAY_MISSING:.0%} apart: data missing or extra)"]


def _row_key(row) -> str:
    """One result row as a comparable string: every field, numbers to the cent, numeric internal ids the copy leaves
    null dropped (unless --strict-ids)."""
    if not isinstance(row, dict):
        return json.dumps(row, sort_keys=True, default=str)
    out = {}
    for k, v in row.items():
        if not STRICT_IDS and k in NUMERIC_IDS and (v is None or isinstance(v, int)) and not isinstance(v, bool):
            continue
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            v = round(float(v), 2)
        out[k] = v
    return json.dumps(out, sort_keys=True, default=str)


def cmp_rows_unordered(live: dict, copy: dict) -> list[str]:
    """The answers' result rows as multisets (every field of every row, any order; see _row_key), then every other
    field of the answers (page metadata, messages, limit) exactly. For endpoints whose row order live does not fix:
    autocomplete_naics (no ORDER BY) and spending_by_transaction (no tie-breaker on the sort value)."""
    lr, cr = _rows(live, copy)
    lc = collections.Counter(_row_key(r) for r in lr)
    cc = collections.Counter(_row_key(r) for r in cr)
    out = [] if len(lr) == len(cr) else [f"results: live {len(lr)} rows copy {len(cr)}"]
    only_live = list((lc - cc).elements())
    only_copy = list((cc - lc).elements())
    if only_live:
        out.append(f"results only live ({len(only_live)}): {'; '.join(only_live[:5])}")
    if only_copy:
        out.append(f"results only copy ({len(only_copy)}): {'; '.join(only_copy[:5])}")
    out += deep_diff({k: v for k, v in live.items() if k != "results"},
                     {k: v for k, v in copy.items() if k != "results"})
    return out


def cmp_tx_search(live: dict, copy: dict) -> list[str]:
    """spending_by_transaction: live sorts on the one field with no tie-breaker, so rows with equal sort values come
    in no fixed order (the copy answers only when the set of rows on the page is fixed). Rows compared as a set, every
    field; page metadata and messages exactly."""
    return cmp_rows_unordered(live, copy)


def cmp_ac_naics(live: dict, copy: dict) -> list[str]:
    """NAICS autocomplete: no ORDER BY upstream (the copy answers only when every match fits the limit). Rows
    compared as a set, every field (code, description, year_retired)."""
    return cmp_rows_unordered(live, copy)


def cmp_recipients(live: dict, copy: dict) -> list[str]:
    lr, cr = _rows(live, copy)
    out = []
    lk = [(r.get("name"), r.get("recipient_level")) for r in lr]
    ck = [(r.get("name"), r.get("recipient_level")) for r in cr]
    if lk != ck:
        # The differing rows with amounts first: a long line gets cut in the log, and the full lists alone did not
        # show which rows moved (2026-12-20).
        diff = [f"#{i + 1} live {r and (r.get('code'), r.get('amount'))} copy {c and (c.get('code'), c.get('amount'))}"
                for i, (r, c) in enumerate(itertools.zip_longest(lr, cr))
                if (r and (r.get("code"), r.get("name"))) != (c and (c.get("code"), c.get("name")))]
        out.append(f"results differ at {'; '.join(diff)}")
        out.append(f"results: live {lk} copy {ck}")
    for a, b in zip(lr, cr):
        la, ca = a.get("amount"), b.get("amount")
        if la is not None and ca is not None and abs(float(la) - float(ca)) > max(1.0, 0.001 * abs(float(la))):
            out.append(f"{a.get('name')} amount: live {la} copy {ca}")
    return out


def cmp_names(field: str):
    def f(live: dict, copy: dict) -> list[str]:
        lr, cr = _rows(live, copy)
        lk, ck = [r.get(field) for r in lr], [r.get(field) for r in cr]
        out = [] if lk == ck else [f"results: live {lk} copy {ck}"]
        if live.get("count") is not None and live.get("count") != copy.get("count"):
            out.append(f"count: live {live.get('count')} copy {copy.get('count')}")
        return out
    return f


def cmp_ac_code(live: dict, copy: dict) -> list[str]:
    """PSC autocomplete: every row in order. (NAICS: cmp_ac_naics.)"""
    return deep_diff(live, copy)


def cmp_ac_agency(live: dict, copy: dict) -> list[str]:
    """Agency autocomplete: every row in order with its ids, codes and abbreviations, and the messages."""
    return deep_diff(live, copy)


def cmp_last_updated(live: dict, copy: dict) -> list[str]:
    try:
        l = dt.datetime.strptime(live["last_updated"], "%m/%d/%Y").date()
        c = dt.datetime.strptime(copy["last_updated"], "%m/%d/%Y").date()
    except (KeyError, TypeError, ValueError):
        return [f"last_updated: live {live.get('last_updated')!r} copy {copy.get('last_updated')!r}"]
    # The copy reports its own data date; it may trail live by the sync's lag, never lead it or fall far behind.
    return [] if 0 <= (l - c).days <= 3 else [f"last_updated: live {l} copy {c}"]


COMPARE = {"awards": cmp_awards, "count": cmp_count, "detail": cmp_detail, "transactions": cmp_transactions,
           "idv_children": cmp_idv_children, "idv_activity": cmp_idv_activity, "idv_amounts": cmp_idv_amounts,
           "category": cmp_category, "over_time": cmp_over_time, "day_total": cmp_day_total, "transactions_search": cmp_tx_search,
           "recipients": cmp_recipients, "ac_recipient": cmp_names("recipient_name"), "ac_psc": cmp_ac_code,
           "ac_naics": cmp_ac_naics, "ac_agency": cmp_ac_agency, "last_updated": cmp_last_updated,
           "exact": cmp_exact, "funding": cmp_funding}


# ---------------------------------------------------------------------------
# Asking
# ---------------------------------------------------------------------------

class Live:
    def __init__(self, base: str = LIVE, gap: float = LIVE_GAP_SECONDS, timeout: float = 90):
        self.base, self.gap, self.timeout, self.last = base, gap, timeout, 0.0

    def __call__(self, method: str, path: str, body) -> dict:
        for attempt in (1, 2):
            wait = self.last + self.gap - time.monotonic()
            if wait > 0:
                time.sleep(wait)
            data = json.dumps(body).encode() if method == "POST" else None
            req = urllib.request.Request(self.base + path, data=data, method=method,
                                         headers={"Content-Type": "application/json", "User-Agent": UA})
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as r:
                    return json.load(r)
            except urllib.error.HTTPError as e:
                if e.code < 500 or attempt == 2:
                    raise
            except (urllib.error.URLError, TimeoutError):
                if attempt == 2:
                    raise
            finally:
                self.last = time.monotonic()
        raise RuntimeError("unreachable")


_HEALTH_SCRIPT = ("import sys,urllib.request\n"
                  "sys.stdout.write(urllib.request.urlopen('http://127.0.0.1:8080/health',timeout=60).read().decode())\n")
_EXEC_SCRIPT = ("import sys,urllib.request\n"
                "r=urllib.request.urlopen(urllib.request.Request('http://127.0.0.1:8080/answer',data=sys.stdin.buffer"
                ".read(),headers={'Content-Type':'application/json'}),timeout=120)\n"
                "sys.stdout.write(r.read().decode())\n")


class Copy:
    def __init__(self, url: str | None = None, container: str | None = None, seconds: float = 60,
                 ssh: str | None = None):
        self.url, self.container, self.seconds, self.ssh = url, container, seconds, ssh

    def __call__(self, method: str, path: str, body) -> dict:
        path, _, query = path.partition("?")  # the copy takes query parameters apart from the path
        params = dict(urllib.parse.parse_qsl(query)) if method == "GET" else None
        req = {"method": method, "path": path, "params": params,
               "body": body if method == "POST" else None, "seconds": self.seconds}
        payload = json.dumps(req).encode()
        if self.container:
            cmd = ["docker", "exec", "-i", self.container, "python3", "-c", _EXEC_SCRIPT]
            if self.ssh:  # from another machine: the same command on the Origin
                cmd = ["ssh", self.ssh, " ".join(shlex.quote(c) for c in cmd)]
            r = subprocess.run(cmd, input=payload, capture_output=True, timeout=self.seconds + 60)
            if r.returncode != 0:
                raise RuntimeError(f"docker exec failed (exit {r.returncode})")
            return json.loads(r.stdout)
        http = urllib.request.Request(self.url.rstrip("/") + "/answer", data=payload,
                                      headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(http, timeout=self.seconds + 30) as r:
            return json.load(r)

    def health(self) -> dict:
        """The copy's GET /health."""
        if self.container:
            cmd = ["docker", "exec", "-i", self.container, "python3", "-c", _HEALTH_SCRIPT]
            if self.ssh:
                cmd = ["ssh", self.ssh, " ".join(shlex.quote(c) for c in cmd)]
            r = subprocess.run(cmd, capture_output=True, timeout=120)
            if r.returncode != 0:
                raise RuntimeError(f"docker exec failed (exit {r.returncode})")
            return json.loads(r.stdout)
        with urllib.request.urlopen(self.url.rstrip("/") + "/health", timeout=60) as r:
            return json.load(r)

    def started_at(self) -> str | None:
        """The copy container's start time (docker inspect), or None without a container or when unreadable."""
        if not self.container:
            return None
        cmd = ["docker", "inspect", "-f", "{{.State.StartedAt}}", self.container]
        if self.ssh:
            cmd = ["ssh", self.ssh, " ".join(shlex.quote(c) for c in cmd)]
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
        except (OSError, subprocess.SubprocessError):
            return None
        return (r.stdout.strip() or None) if r.returncode == 0 else None


def cmp_freshness(live_last_updated: str, health: dict) -> list[str] | None:
    """The assistance copy's newest last_modified_date against live's last_updated (MM/DD/YYYY). None: no
    assistance copy to check (off, or a file from before newest_last_modified was recorded)."""
    a = (health or {}).get("assistance") or {}
    if not a.get("enabled") or not a.get("present"):
        return None
    newest = a.get("newest_last_modified")
    if not newest:
        return ["note: the assistance copy records no newest_last_modified yet (made before it was kept); not checked"]
    try:
        live_day = dt.datetime.strptime(str(live_last_updated), "%m/%d/%Y").date()
        copy_day = dt.date.fromisoformat(str(newest)[:10])
    except ValueError:
        return [f"freshness: live last_updated {live_last_updated!r}, copy newest_last_modified {newest!r} unreadable"]
    lag = (live_day - copy_day).days
    if lag > ASSIST_FRESH_DAYS:
        return [f"freshness: the assistance copy's newest change is {copy_day}, {lag} days before live's last update "
                f"{live_day} (more than {ASSIST_FRESH_DAYS}; the copy claims checked through "
                f"{a.get('checked_through')})"]
    return []


def _recheck_amounts(diffs: list[str], live_ans: dict, copy_ans: dict, live, out) -> list[str]:
    """Live's award search reads its own search index, which can trail live's award record: when the copy's
    "Award Amount" equals live's award detail total_obligation (the transaction sum), the copy is right and live's
    search index is behind. Those are noted, not counted."""
    copy_rows = {r.get("generated_internal_id"): r for r in copy_ans.get("results") or []}
    keep = []
    for d in diffs:
        rid = next((r.get("generated_internal_id") for r in live_ans.get("results") or []
                    if d.startswith(f"{r.get('Award ID')} Award Amount:")), None)
        if rid and rid in copy_rows:
            try:
                detail = live("GET", f"/api/v2/awards/{rid}/", None)
            except Exception:  # noqa: BLE001 - cannot recheck: keep the difference
                detail = {}
            if money_eq(detail.get("total_obligation"), copy_rows[rid].get("Award Amount")):
                out(f"    note: {rid}: copy {copy_rows[rid].get('Award Amount')} = live award detail; live's search "
                    f"index is behind")
                continue
        keep.append(d)
    return keep


def add_refetch_days(path: str, days: list[str]) -> list[str]:
    """Merge these days into the re-fetch file (a JSON list of YYYY-MM-DD); returns the full list. Skipped when its
    folder does not exist (the compare run from a laptop)."""
    if not os.path.isdir(os.path.dirname(path) or "."):
        raise OSError("folder missing")
    try:
        with open(path) as f:
            have = [str(d) for d in json.load(f)]
    except (OSError, ValueError):
        have = []
    merged = sorted(set(have) | set(days))
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(merged, f)
    os.replace(tmp, path)
    return merged


def resolve_query(q: dict, live, found: dict) -> dict | None:
    """Fill "{id}" / "{uei}" in a recipient question from live's own recipient search (one live call per keyword,
    kept in `found`): the first row of the wanted level (any level when None). None when live lists no such row."""
    r = q.get("resolve")
    if not r:
        return q
    key = (r["keyword"], r.get("award_type") or "all")
    if key not in found:
        found[key] = live("POST", "/api/v2/recipient/", {"keyword": r["keyword"], "award_type": key[1], "limit": 25,
                                                         "page": 1, "sort": "amount", "order": "desc"})
    rows = [x for x in found[key].get("results") or [] if r.get("level") in (None, x.get("recipient_level"))]
    if not rows or not rows[0].get("id") or not (rows[0].get("uei") or rows[0].get("duns")):
        return None
    path = q["path"].replace("{id}", rows[0]["id"]).replace("{uei}", rows[0].get("uei") or rows[0].get("duns"))
    return {**q, "path": path, "name": f"{q['name']} ({rows[0].get('name')}, {rows[0]['id']})"}


def run(qs: list[dict], copy, live, out=print) -> dict:
    tally = {"compared": 0, "matched": 0, "mismatched": 0, "passed": 0, "copy_errors": 0, "live_errors": 0,
             "off_days": [], "mismatch_names": [], "errored": []}
    found: dict = {}
    for q in qs:
        asked = q
        if q["kind"] == "freshness":
            errors, mismatched = tally["copy_errors"], tally["mismatched"]
            _freshness(q, copy, live, found, tally, out)
            if tally["copy_errors"] > errors:
                tally["errored"].append(asked)
            if tally["mismatched"] > mismatched:
                tally["mismatch_names"].append(asked["name"])
            continue
        try:
            q = resolve_query(q, live, found)
        except Exception as e:  # noqa: BLE001
            tally["live_errors"] += 1
            out(f"LIVE-ERROR {q['name']}: recipient lookup {type(e).__name__} {getattr(e, 'code', '')}".rstrip())
            continue
        if q is None:
            tally["live_errors"] += 1
            out("LIVE-ERROR recipient lookup found no matching row; question skipped")
            continue
        try:
            got = copy(q["method"], q["path"], q["body"])
        except Exception as e:  # noqa: BLE001 - reported, counted
            tally["copy_errors"] += 1
            tally["errored"].append(asked)
            out(f"COPY-ERROR {q['name']}: {type(e).__name__}")
            continue
        if "answer" not in got:
            tally["passed"] += 1
            out(f"pass       {q['name']}: copy declined ({got.get('pass')})")
            continue
        try:
            want = live(q["method"], q["path"], q["body"])
        except Exception as e:  # noqa: BLE001
            tally["live_errors"] += 1
            out(f"LIVE-ERROR {q['name']}: {type(e).__name__} {getattr(e, 'code', '')}".rstrip())
            continue
        if q["kind"] == "last_updated":
            found["last_updated"] = want.get("last_updated")
        tally["compared"] += 1
        diffs = COMPARE[q["kind"]](want, got["answer"])
        if q["kind"] == "awards" and diffs:
            diffs = _recheck_amounts(diffs, want, got["answer"], live, out)
        notes = [d for d in diffs if d.startswith("note: ")]
        if q["kind"] == "day_total" and any(d.startswith("note: refetch:") for d in notes):
            tally["off_days"].append(q["body"]["filters"]["time_period"][0]["start_date"])
        diffs = [d for d in diffs if not d.startswith("note: ")]
        if diffs:
            tally["mismatched"] += 1
            tally["mismatch_names"].append(asked["name"])  # before resolve_query added live's ids: stable by day
            if q["kind"] == "day_total":
                tally["off_days"].append(q["body"]["filters"]["time_period"][0]["start_date"])
            out(f"MISMATCH   {q['name']} (copy data date {got.get('data_date')})")
            for d in diffs[:8]:
                out(f"    {d[:1500]}")
            if len(diffs) > 8:
                out(f"    ... {len(diffs) - 8} more")
        else:
            tally["matched"] += 1
            out(f"ok         {q['name']}")
        for d in notes[:4]:
            out(f"    {d[:600]}")
    return tally


def _freshness(q: dict, copy, live, found: dict, tally: dict, out) -> None:
    """The copy-only freshness question: live's last_updated from the awards_last_updated answer already fetched
    (one live call only when that question was left out)."""
    health = getattr(copy, "health", None)
    if health is None:
        tally["passed"] += 1
        out(f"pass       {q['name']}: copy has no health check")
        return
    try:
        h = health()
    except Exception as e:  # noqa: BLE001
        tally["copy_errors"] += 1
        out(f"COPY-ERROR {q['name']}: {type(e).__name__}")
        return
    if not ((h or {}).get("assistance") or {}).get("enabled"):
        tally["passed"] += 1
        out(f"pass       {q['name']}: no assistance copy")
        return
    if found.get("last_updated") is None:
        try:
            found["last_updated"] = live("GET", "/api/v2/awards/last_updated/", None).get("last_updated")
        except Exception as e:  # noqa: BLE001
            tally["live_errors"] += 1
            out(f"LIVE-ERROR {q['name']}: {type(e).__name__} {getattr(e, 'code', '')}".rstrip())
            return
    diffs = cmp_freshness(found["last_updated"], h)
    if diffs is None:
        tally["passed"] += 1
        out(f"pass       {q['name']}: no assistance copy file")
        return
    tally["compared"] += 1
    notes = [d for d in diffs if d.startswith("note: ")]
    diffs = [d for d in diffs if not d.startswith("note: ")]
    if diffs:
        tally["mismatched"] += 1
        out(f"MISMATCH   {q['name']}")
        for d in diffs:
            out(f"    {d}")
    else:
        tally["matched"] += 1
        out(f"ok         {q['name']}")
    for d in notes:
        out(f"    {d}")


def wait_healthy(copy, seconds: float = HEALTHY_WAIT_SECONDS, sleep=time.sleep) -> bool:
    """True once the copy's /health answers (polled every 10 s up to `seconds`); True when it has no health check."""
    health = getattr(copy, "health", None)
    if health is None:
        return True
    waited = 0.0
    while True:
        try:
            health()
            return True
        except Exception:  # noqa: BLE001 - still starting
            if waited >= seconds:
                return False
            sleep(10)
            waited += 10


def ask_errored_again(tally: dict, copy, live, out=print, sleep=time.sleep) -> dict:
    """Ask the questions the copy errored on once more, after its /health answers; the tally then counts the
    second answers instead (an error left is still an error)."""
    errored = tally.get("errored") or []
    if not errored:
        return tally
    out(f"asking the {len(errored)} errored questions again")
    if not wait_healthy(copy, sleep=sleep):
        out("the copy's /health did not answer; errored questions not asked again")
        return tally
    again = run(errored, copy, live, out)
    merged = dict(tally)
    merged["copy_errors"] = again["copy_errors"]
    for key in ("compared", "matched", "mismatched", "passed", "live_errors"):
        merged[key] = tally[key] + again[key]
    merged["off_days"] = tally["off_days"] + again["off_days"]
    merged["mismatch_names"] = tally["mismatch_names"] + again["mismatch_names"]
    merged["errored"] = again["errored"]
    return merged


def write_result(path: str, tally: dict, code: int, restarted: bool, now: dt.datetime | None = None) -> None:
    """compare-last.json for the origin server's alarm (atomic). Skipped when its folder does not exist."""
    if not path or not os.path.isdir(os.path.dirname(path) or "."):
        return
    result = {"finished_at": (now or dt.datetime.now(dt.timezone.utc)).isoformat(timespec="seconds"), "exit": code,
              "mismatches": sorted(set(tally["mismatch_names"])), "compared": tally["compared"],
              "copy_errors": tally["copy_errors"], "live_errors": tally["live_errors"], "copy_restarted": restarted}
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(result, f)
    os.replace(tmp, path)


def exit_code(tally: dict, n_queries: int) -> int:
    if tally["mismatched"]:
        return 1
    if tally["copy_errors"] == n_queries or (tally["compared"] == 0 and tally["live_errors"]):
        return 2
    if tally["copy_errors"]:
        return 3  # checks that did not run are not a pass
    return 0


def tools_from_env(paths: list[str]) -> list[str]:
    value = ""
    for p in paths:
        try:
            lines = open(p).read().splitlines()
        except OSError:
            continue
        for line in lines:
            if line.strip().startswith("USASPENDING_COPY_TOOLS="):
                value = line.split("=", 1)[1].strip().strip('"').strip("'")
    return [t.strip() for t in value.split(",") if t.strip()]


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    g = p.add_mutually_exclusive_group()
    g.add_argument("--copy-url", help="the copy service's base URL (POST <url>/answer)")
    g.add_argument("--copy-container", help="ask the copy through docker exec into this container")
    p.add_argument("--ssh", metavar="HOST", help="with --copy-container: run docker exec on this host over ssh")
    p.add_argument("--strict-ids", action="store_true", help="count a null internal_id as a mismatch")
    p.add_argument("--only", help="comma list of tool names")
    p.add_argument("--tools-from-env", nargs="+", metavar="FILE",
                   help="compare only the tools USASPENDING_COPY_TOOLS lists in these env files (the last file that "
                        "sets it wins, as in compose); missing files are skipped")
    p.add_argument("--list", action="store_true", help="print the queries and exit")
    p.add_argument("--copy-seconds", type=float, default=60, help="query limit asked of the copy")
    p.add_argument("--refetch-file", default=REFETCH_FILE,
                   help="add days off by more than DAY_MISSING here for the next sync to re-fetch ('' = off)")
    p.add_argument("--result-file", default=RESULT_FILE,
                   help="write the run's result (mismatched questions, errors, restart) here for the alarm ('' = off)")
    args = p.parse_args(argv)
    global STRICT_IDS
    STRICT_IDS = args.strict_ids
    qs = queries()
    if args.tools_from_env:
        listed = tools_from_env(args.tools_from_env)
        args.only = ",".join(listed) if listed else None
        if not listed:
            print("summary: no tools ask the copy (USASPENDING_COPY_TOOLS empty); nothing to compare")
            return 0
    if args.only:
        want = {t.strip() for t in args.only.split(",") if t.strip()}
        qs = [q for q in qs if q["tool"] in want]
    if args.list:
        for q in qs:
            print(json.dumps({k: q[k] for k in ("name", "method", "path", "body", "resolve") if k in q}))
        return 0
    copy = Copy(args.copy_url or (None if args.copy_container else "http://127.0.0.1:8080"), args.copy_container,
                args.copy_seconds, args.ssh)
    t0 = time.time()
    started = copy.started_at()
    live = Live()
    tally = run(qs, copy, live)
    tally = ask_errored_again(tally, copy, live)
    ended = copy.started_at()
    restarted = bool(started and ended and started != ended)
    if restarted:
        print(f"the copy restarted during the run (started {started}, now {ended})")
    print(f"summary: {len(qs)} queries, {tally['compared']} compared, {tally['matched']} matched, "
          f"{tally['mismatched']} MISMATCHED, {tally['passed']} passed to live, {tally['copy_errors']} copy errors, "
          f"{tally['live_errors']} live errors, {time.time() - t0:.0f}s")
    if tally["off_days"] and args.refetch_file:
        try:
            print(f"days for the next sync to re-fetch: {', '.join(add_refetch_days(args.refetch_file, tally['off_days']))}")
        except OSError as e:
            print(f"could not write {args.refetch_file}: {e}")
    code = exit_code(tally, len(qs))
    try:
        write_result(args.result_file, tally, code, restarted)
    except OSError as e:
        print(f"could not write {args.result_file}: {e}")
    return code


if __name__ == "__main__":
    sys.exit(main())
