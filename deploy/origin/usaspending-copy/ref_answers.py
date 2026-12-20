"""Answers from saved reference snapshots: the CFDA (assistance listing) and glossary autocompletes.

Standard library only: server.py answers with it, and ref_snapshot.py checks every saved live answer against it
before it writes a snapshot, so the two never disagree on the rules.

Upstream (usaspending-api references/v2/views/autocomplete.py; checked against the saved live answers by
ref_snapshot.py, which marks a snapshot unverified when any answer differs):
  cfda      text that is digits once the dots are removed matches inside program_number; any other text inside
            program_title or popular_name. Rows: program_number, program_title, popular_name. No ORDER BY.
  glossary  text inside term. {"search_text", "results", "count", "matched_terms"}: matched_terms in table order
            (no ORDER BY), results every matching term in term order, both cut at the limit.
Matching is Django's icontains, Postgres UPPER(x) LIKE UPPER('%text%').

Neither query has an ORDER BY, so live returns rows in the table's own order. That order is not in any response
as a whole; the snapshot learns it from live's answers: within one answer, consecutive rows are in table order
(an edge a -> b). The snapshot keeps its rows in one order consistent with every edge, plus the edges. An answer
with two or more rows is given only when each consecutive pair of its rows is ordered by a chain of edges;
otherwise the copy cannot prove live's order and the call passes.
"""
from __future__ import annotations

import json
from typing import Any


class Pass(Exception):
    """Replaced by server.Pass when the server imports this module."""


_ASCII_UP = str.maketrans("abcdefghijklmnopqrstuvwxyz", "ABCDEFGHIJKLMNOPQRSTUVWXYZ")
MAX_PATH_VISITS = 20000  # nodes visited per pair when proving an order through other rows; more passes


def icontains(up: str, value: Any) -> bool:
    """Postgres `UPPER(value) LIKE '%up%'` for an ASCII search text already upper-cased. Python and Postgres
    upper-case some non-ASCII letters differently: a value where that changes the outcome passes."""
    if value is None:
        return False
    value = str(value)
    hit = up in value.translate(_ASCII_UP)
    if not value.isascii() and hit != (up in value.upper()):
        raise Pass("non_ascii_value")
    return hit


def row_key(row: Any) -> str:
    return json.dumps(row, sort_keys=True)


# ---------------------------------------------------------------------------
# Table order from live's answers
# ---------------------------------------------------------------------------

def merge_order(answers: list[list[Any]]) -> tuple[list[Any], list[list[int]], bool]:
    """(rows, edges, consistent) from several live answers, each a list of rows in live's order.

    rows: every distinct row once, in an order that keeps every answer's order when one exists (Kahn's algorithm,
    ties broken by first appearance). edges: [i, j] pairs (indexes into rows) for rows consecutive in some answer.
    consistent: False when the answers contradict each other (no single table order fits them all, for example
    because the table changed between two answers); rows are then in first-seen order and edges is empty."""
    first: dict[str, int] = {}
    rows: list[Any] = []
    for ans in answers:
        for r in ans:
            k = row_key(r)
            if k not in first:
                first[k] = len(rows)
                rows.append(r)
    succ: dict[int, set[int]] = {}
    indeg = [0] * len(rows)
    for ans in answers:
        ids = [first[row_key(r)] for r in ans]
        for a, b in zip(ids, ids[1:]):
            if a == b:
                return rows, [], False
            if b not in succ.setdefault(a, set()):
                succ[a].add(b)
                indeg[b] += 1
    import heapq
    ready = [i for i in range(len(rows)) if indeg[i] == 0]
    heapq.heapify(ready)
    order: list[int] = []
    while ready:
        i = heapq.heappop(ready)
        order.append(i)
        for j in succ.get(i, ()):
            indeg[j] -= 1
            if indeg[j] == 0:
                heapq.heappush(ready, j)
    if len(order) != len(rows):
        return rows, [], False
    pos = {old: new for new, old in enumerate(order)}
    edges = sorted([pos[a], pos[b]] for a, bs in succ.items() for b in bs)
    return [rows[i] for i in order], edges, True


class Order:
    """Proves that one row of a snapshot comes before another in live's table order."""

    def __init__(self, n: int, edges: list[list[int]]) -> None:
        self.succ: dict[int, list[int]] = {}
        self.direct: set[tuple[int, int]] = set()
        for a, b in edges:
            if not (0 <= a < b < n):
                raise ValueError("edge out of order")
            self.succ.setdefault(a, []).append(b)
            self.direct.add((a, b))
        # chain[i]: how many of the pairs (0,1) .. (i-1,i) are not edges; a run with none is ordered.
        self.chain = [0] * max(n, 1)
        for i in range(1, n):
            self.chain[i] = self.chain[i - 1] + (0 if (i - 1, i) in self.direct else 1)

    def before(self, a: int, b: int) -> bool:
        """True when a chain of edges leads from row a to row b (a < b)."""
        if (a, b) in self.direct or self.chain[b] == self.chain[a]:
            return True
        seen, todo, visits = {a}, [a], 0
        while todo:
            i = todo.pop()
            for j in self.succ.get(i, ()):
                if j == b:
                    return True
                if j < b and j not in seen:
                    visits += 1
                    if visits > MAX_PATH_VISITS:
                        return False
                    seen.add(j)
                    todo.append(j)
        return False


def _ordered(snap: dict[str, Any], hits: list[int]) -> None:
    if len(hits) < 2:
        return
    edges, cached = snap.get("edges") or [], snap.get("_order")
    if cached is not None and cached[0] is edges and cached[1] is snap["rows"]:
        order = cached[2]
    else:  # built once per loaded file (kept in the snapshot dict; a copied dict with other edges rebuilds)
        order = Order(len(snap["rows"]), edges)
        snap["_order"] = (edges, snap["rows"], order)
    for a, b in zip(hits, hits[1:]):
        if not order.before(a, b):
            raise Pass("order_unknown")


def usable(snap: Any, kind: str) -> dict[str, Any]:
    """The snapshot if it is complete, verified and consistent; else Pass."""
    if not isinstance(snap, dict) or not isinstance(snap.get("rows"), list):
        raise Pass(f"no_{kind}_snapshot")
    if snap.get("complete") is not True or snap.get("verified") is not True or snap.get("consistent") is not True:
        raise Pass(f"{kind}_snapshot_unverified")
    return snap


# ---------------------------------------------------------------------------
# The two autocompletes
# ---------------------------------------------------------------------------

def cfda_numeric(text: str) -> bool:
    """Upstream: search_text.replace(".", "").isnumeric() searches program numbers."""
    return text.replace(".", "").isnumeric()


CFDA_NUMBER_MAX_LEN = 7  # program numbers are NN.XXX (6); one more for safety


def normal_number(number: Any) -> bool:
    """A program number of the NN. shape (two digits and a dot), the only kind the number sweep can list."""
    n = str(number or "")
    return len(n) >= 3 and n[:2].isdigit() and n[:2].isascii() and n[2] == "."


def in_open(number: Any, open_nodes: list[str]) -> bool:
    """True when a program number lies in a region the number sweep could not list: it starts with a text whose
    answer was a full page and the next character is not a digit (the sweep can only go deeper with digits: live
    treats any text with a letter as a title search)."""
    n = str(number or "")
    return any(n.startswith(f) and (len(n) == len(f) or not n[len(f)].isdigit()) for f in open_nodes)


def numbers_covered(text: str, open_nodes: list[str]) -> bool:
    """True when no program number in an open region (F + a letter + up to CFDA_NUMBER_MAX_LEN chars) can contain
    this digits-and-dots text: the text is not inside F, and it is not a digit run short enough to sit after the
    letter."""
    for f in open_nodes:
        if text in f or (text.isdigit() and len(text) <= CFDA_NUMBER_MAX_LEN - len(f) - 1):
            return False
    return True


def cfda_answer(snap: dict[str, Any], text: str, limit: int) -> dict[str, Any]:
    """Passes (never guesses) when: the snapshot predates the coverage fields; a program-number text could match a
    row the sweep could not list; a title text while any such row may exist (unless a title sweep closed them); or
    the copy knows as many matches as live's page cap (live's answer is then cut by its cap, whose rule is not
    proven: on 2026-12-20 the saved "10." answer differed exactly there)."""
    if "open_nodes" not in snap:
        raise Pass("cfda_snapshot_format")
    open_nodes = snap.get("open_nodes") or []
    up = text.translate(_ASCII_UP)
    rows = snap["rows"]
    if cfda_numeric(text):
        if not numbers_covered(up, open_nodes):
            raise Pass("cfda_numbers_incomplete")
        hits = [i for i, r in enumerate(rows) if icontains(up, r.get("program_number"))]
    else:
        if open_nodes and not snap.get("titles_complete"):
            raise Pass("cfda_titles_incomplete")
        hits = [i for i, r in enumerate(rows)
                if icontains(up, r.get("program_title")) or icontains(up, r.get("popular_name"))]
    if any(not normal_number(rows[i].get("program_number")) for i in hits):
        raise Pass("cfda_odd_row")  # a known odd row (null.001): the sweep cannot vouch for others like it
    cap = snap.get("page_cap")
    if isinstance(cap, int) and cap > 0 and len(hits) >= cap:
        raise Pass("cfda_cap_page")
    _ordered(snap, hits)
    return {**(snap.get("envelope") or {}), "results": [rows[i] for i in hits[:limit]]}


def _collation_keys(term: str) -> tuple[str, str, str]:
    """Sort keys for the collations live's database might use: C (bytes), case-insensitive, and case-insensitive
    with spaces and punctuation ignored at the first level (glibc / ICU locales such as en_US.UTF-8)."""
    up = term.upper()
    return term, up, "".join(c for c in up if c.isalnum())


def sorted_terms(terms: list[str], limit: int) -> list[str]:
    """The first `limit` terms in live's ORDER BY term, when every likely collation gives the same answer; else
    Pass. Non-ASCII terms, and distinct terms that tie once case and punctuation are ignored, pass."""
    if not all(t.isascii() for t in terms):
        raise Pass("term_order_collation")
    keys = [_collation_keys(t) for t in terms]
    if len({k[2] for k in keys}) != len(set(terms)):
        raise Pass("term_order_collation")
    cuts = [[t for _, t in sorted(zip((k[i] for k in keys), terms))][:limit] for i in range(3)]
    if not cuts[0] == cuts[1] == cuts[2]:
        raise Pass("term_order_collation")
    return cuts[0]


def glossary_answer(snap: dict[str, Any], text: str, limit: int) -> dict[str, Any]:
    """Live (checked on the origin server, 2026-12-20): `matched_terms` are the matching rows in table order, cut at
    the limit; `results` are ALL matching terms sorted by term (ORDER BY term), then cut at the limit, so they are
    usually not the names of matched_terms; `count` is the number returned (len(results))."""
    up = text.translate(_ASCII_UP)
    rows = snap["rows"]
    hits = [i for i, r in enumerate(rows) if icontains(up, r.get("term"))]
    _ordered(snap, hits)
    take = [rows[i] for i in hits[:limit]]
    names = sorted_terms([str(rows[i].get("term")) for i in hits], limit)
    return {"search_text": text, "results": names, "count": len(names), "matched_terms": take}


# ---------------------------------------------------------------------------
# Shared-name sub-tier codes (agencies.json shared_name_codes)
# ---------------------------------------------------------------------------

def _int_id(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def shared_name_proofs(meta: dict[str, Any], rows: dict[Any, dict[str, Any]],
                       named: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """{code: proof} for the shared-name sub-tier codes (FAS 4730 / 4732 / 4735) whose award-detail proof in
    agencies.json shared_name_codes (ref_snapshot.prove_shared_codes) holds up, given the codes already named
    (`named`: code -> {"id": ...}) and the agency rows by id. server.py _subagency_names names these codes and
    ref_snapshot.subtier_coverage counts them, both from this one rule.

    A proof is used only when all of these hold; any doubt leaves the code unnamed (its rows pass):
      - its name has two or more codes in its top tier (subtier_codes_by_toptier), this code among them, and the
        code is on no agency row of its own (id_by_subtier_code) and not already named;
      - the sub-tier and top-tier names are present;
      - the agency id is an integer that no other proof, named code or coded agency row uses (live's Agency to
        SubtierAgency key is one-to-one), and if that id is a known row, the row has no other code and the same top
        tier and name;
      - the top-tier table id is an integer equal to the file's verified one (toptier_agency_ids)."""
    proofs = meta.get("shared_name_codes")
    by_top = meta.get("subtier_codes_by_toptier")
    if not isinstance(proofs, dict) or not isinstance(by_top, dict):
        return {}
    table_ids = meta.get("toptier_agency_ids") or {}
    on_rows = meta.get("id_by_subtier_code") or {}
    taken = {v.get("id") for v in named.values() if isinstance(v, dict)}
    taken |= {v for v in on_rows.values() if _int_id(v)}
    uses: dict[int, int] = {}
    for p in proofs.values():
        if isinstance(p, dict) and _int_id(p.get("id")):
            uses[p["id"]] = uses.get(p["id"], 0) + 1
    out: dict[str, dict[str, Any]] = {}
    for code, p in sorted(proofs.items()):
        if not isinstance(p, dict):
            continue
        tc, sub, top = p.get("toptier_code"), p.get("subtier_name"), p.get("toptier_name")
        rid, tid = p.get("id"), p.get("toptier_agency_id")
        if not (isinstance(sub, str) and sub.strip() and isinstance(top, str) and top.strip()):
            continue
        names = by_top.get(tc)
        known = names.get(sub.upper()) if isinstance(names, dict) else None
        if not isinstance(known, list) or code not in known or len(known) < 2:
            continue
        if code in named or code in on_rows:
            continue
        if not _int_id(rid) or not _int_id(tid) or tid != table_ids.get(tc):
            continue
        if rid in taken or uses.get(rid) != 1:
            continue
        r = rows.get(rid)
        if r is not None and (r.get("subtier_code") not in (None, code) or r.get("toptier_code") != tc
                              or str(r.get("subtier_name") or "").upper() != sub.upper()):
            continue
        out[str(code)] = p
    return out
