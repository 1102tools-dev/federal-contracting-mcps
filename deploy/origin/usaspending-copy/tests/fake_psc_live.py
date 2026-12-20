"""A stand-in for live USAspending's PSC table and the two endpoints that read it, for tests.

The filter tree is a line-by-line port of usaspending-api references/v2/views/filter_tree/psc_filter_tree.py
(PSCFilterTree.raw_search and its tier searches, Django Q filters written out as Python), and the autocomplete of
references/v2/views/autocomplete.py PSCAutocompleteViewSet. Rows are kept in a "heap order" of their own, which is
the order a query without ORDER BY returns.
"""
from __future__ import annotations

import re
import urllib.parse
from string import ascii_uppercase, digits

RD, SERVICE, PRODUCT = "Research and Development", "Service", "Product"
GROUPS = {
    RD: {"pattern": r"^A.$", "count_pattern": r"^A...$", "terms": ["A"]},
    SERVICE: {"pattern": r"^[B-Z]$", "count_pattern": r"^[B-Z][A-Z0-9][A-Z0-9][A-Z0-9]$",
              "terms": [c for c in ascii_uppercase if c != "A"]},
    PRODUCT: {"pattern": r"^\d\d$", "count_pattern": r"^\d\d\d\d$", "terms": list(digits)},
}


def _ic(needle: str, value: str) -> bool:
    return needle.upper() in (value or "").upper()


class FakePSC:
    def __init__(self, rows: list[tuple[str, str]]):
        """rows: (code, description) in heap order."""
        self.rows = [{"code": c, "description": d, "length": len(c)} for c, d in rows]
        self.asked: list[tuple[str, str, object]] = []

    # --- psc_filter_tree.py -------------------------------------------------------------------------------------
    def _filter(self, *preds):
        return [r for r in self.rows if all(p(r) for p in preds)]

    def raw_search(self, keys, child_layers, filter_string):
        if not self._path_is_valid(keys):
            return []
        top = len(keys)
        bottom = (child_layers if child_layers != -1 else 3) + top
        retval = tier3 = tier2 = tier1 = []
        if bottom >= 3 or (top == 2 and (keys[0] == PRODUCT or keys[1] == "AU")):
            tier3 = self.tier_3(keys, filter_string)
        if bottom >= 2:
            tier2 = self.tier_2(keys, filter_string, tier3)
        if bottom >= 1:
            tier1 = self.tier_1(keys, filter_string, tier2)
        if top == 3:
            retval = tier3
        if top <= 2:
            tier2 = self._combine(tier2, tier3)
            if top == 2:
                retval = tier3 if (keys[0] == PRODUCT or keys[1] == "AU") else tier2
        if top <= 1:
            tier1 = self._combine(tier1, tier2)
            if top == 1:
                retval = tier1
        if top == 0:
            tt = self.toptier(filter_string, tier1 + tier2)
            tt = self._combine(tt, tier2)
            tt = self._combine(tt, tier1)
            retval = tt
        return retval

    def tier_3(self, anc, f):
        preds = [lambda r: r["length"] == 4]
        if anc:
            parent = anc[-1]
            if len(parent) > 3:
                g = GROUPS.get(parent)
                pat = g["count_pattern"] if g else "(?!)"
                preds.append(lambda r, pat=pat: re.search(pat, r["code"], re.I) is not None)
            else:
                preds.append(lambda r, p=parent: r["code"].startswith(p) and (
                    (not r["code"].endswith("0") and r["code"].startswith("A")) or not r["code"].startswith("A")))
        if f:
            preds.append(lambda r: _ic(f, r["code"]) or _ic(f, r["description"]))
        out = []
        for o in self._filter(*preds):
            c = o["code"]
            if c.isdigit():
                a = [PRODUCT, c[:2]]
            elif c[0] == "A":
                a = [RD, c[:2]] + ([c[:3]] if c[:2] != "AU" else [])
            else:
                a = [SERVICE, c[:1], c[:2]]
            out.append({"id": c, "ancestors": a, "description": o["description"], "count": 0, "children": None})
        return sorted(out, key=lambda x: x["id"])

    def tier_2(self, anc, f, lower=None):
        f0 = (lambda r: (r["length"] == 2 and not r["code"].startswith("A"))
              or (r["code"].endswith("0") and r["code"].startswith("A") and r["length"] == 4))
        ors = []
        if anc:
            parent = anc[-1]
            if len(parent) > 3:
                g = GROUPS.get(parent)
                pat = g["pattern"] if g else "(?!)"
                ors.append(lambda r, pat=pat: re.search(pat, r["code"], re.I) is not None)
            else:
                ors.append(lambda r, p=parent: r["code"].startswith(p))
        if lower:
            codes = list(dict.fromkeys(
                n["id"][:2] if n["id"][:2] == "AU" or n["id"][0] != "A" else n["id"][:3] for n in lower))
            for c in codes:
                ors.append(lambda r, c=c: r["code"] == c)
        if f:
            ors.append(lambda r: _ic(f, r["code"]) or _ic(f, r["description"]))
        q = (lambda r: any(p(r) for p in ors)) if ors else (lambda r: True)
        out = []
        for o in self._filter(f0, q):
            code = o["code"]
            if code.isdigit():
                a = [PRODUCT]
            elif code[0] == "A":
                a = [RD, code[:2]]
                code = code[:3]
            else:
                a = [SERVICE, code[:1]]
            out.append({"id": code, "ancestors": a, "description": o["description"], "count": self.get_count(code),
                        "children": None})
        return sorted(out, key=lambda x: x["id"])

    def tier_1(self, anc, f, lower=None):
        preds = [lambda r: (r["length"] == 1 and r["code"] in GROUPS[SERVICE]["terms"]) or r["length"] == 2]
        ors = []
        if anc:
            g = GROUPS.get(anc[0])
            pat = g["pattern"] if g else "(?!)"
            preds.append(lambda r, pat=pat: re.search(pat, r["code"], re.I) is not None)
        if lower:
            for c in dict.fromkeys(n["id"][:-1] for n in lower):
                ors.append(lambda r, c=c: r["code"] == c)
        if f:
            ors.append(lambda r: _ic(f, r["code"]) or _ic(f, r["description"]))
        q = (lambda r: any(p(r) for p in ors)) if ors else (lambda r: True)
        out = []
        for o in self._filter(*preds, q):
            c = o["code"]
            a = [PRODUCT] if c.isdigit() else [RD] if c[0] == "A" else [SERVICE]
            out.append({"id": c, "ancestors": a, "description": o["description"], "count": self.get_count(c),
                        "children": None})
        return sorted(out, key=lambda x: x["id"])

    def toptier(self, f, tier1=None):
        if not f and not tier1:
            return [{"id": k, "ancestors": [], "description": "", "count": self.get_count(k), "children": None}
                    for k in GROUPS]
        out = []
        if tier1:
            tops = {n["id"][:1] for n in tier1}
            for k in GROUPS:
                if tops & set(GROUPS[k]["terms"]):
                    out.append({"id": k, "ancestors": [], "description": "", "count": self.get_count(k),
                                "children": None})
        return sorted(out, key=lambda x: x["id"])

    @staticmethod
    def _combine(upper, lower):
        for u in upper:
            children = []
            ids = [x["id"] for x in u["children"]] if u["children"] is not None else []
            for n in lower:
                if u["id"] in n["ancestors"] and n["id"] not in ids:
                    children.append(n)
            if children:
                u["children"] = sorted(children, key=lambda x: x["id"])
        return upper

    @staticmethod
    def _path_is_valid(path):
        if len(path) > 1:
            if GROUPS.get(path[0]) is None or not re.match(GROUPS[path[0]]["pattern"], path[1]):
                return False
            for x in range(1, len(path) - 1):
                if not path[x + 1].startswith(path[x]):
                    return False
        return True

    def get_count(self, ident):
        if ident == RD:
            return self._tier_count(r"^[A]", regex=True)
        if ident == SERVICE:
            return self._tier_count(r"^[B-Z]", regex=True)
        if ident == PRODUCT:
            return self._tier_count(r"^\d\d", regex=True)
        if ident.startswith("A") and len(ident) == 3:
            return self._tier_count(ident, exclude_zero=True)
        return self._tier_count(ident)

    def _tier_count(self, ident, regex=False, exclude_zero=False):
        if regex:
            rows = [r for r in self.rows if re.search(ident, r["code"])]
        else:
            rows = [r for r in self.rows if r["code"].startswith(ident) and r["code"] != ident]
        if exclude_zero:
            rows = [r for r in rows if not r["code"].endswith("0")]
        return len({r["code"][:4] for r in rows})

    # --- the endpoints ------------------------------------------------------------------------------------------
    def autocomplete(self, search_text: str, limit: int = 10):
        text = search_text.strip()
        hit = [r for r in self.rows if r["code"] == text.upper()]
        rows = hit if len(text) == 4 and hit else [r for r in self.rows if _ic(text, r["description"])]
        return {"results": [{"product_or_service_code": r["code"], "psc_description": r["description"]}
                            for r in rows[:limit]]}

    def __call__(self, method, path, body):
        self.asked.append((method, path, body))
        if method == "POST" and path == "/api/v2/autocomplete/psc/":
            return self.autocomplete(body["search_text"], body.get("limit", 10))
        u = urllib.parse.urlsplit(path)
        prefix = "/api/v2/references/filter_tree/psc/"
        assert method == "GET" and u.path.startswith(prefix), path
        keys = [urllib.parse.unquote(p) for p in u.path[len(prefix):].split("/") if p]
        q = dict(urllib.parse.parse_qsl(u.query))
        return {"results": self.raw_search(keys, int(q.get("depth", 0)), q.get("filter"))}


def sample_table() -> list[tuple[str, str]]:
    """A small PSC table shaped like live's: R&D with its 'A', 2-, 3- and 4-character rows (AU skipping the
    3-character level, AU10 a 4-character row the tree hides), Service with 1-, 2- and 4-character rows, Product
    with 2-digit groups and 4-digit codes, an expired code; descriptions use the speed check's words."""
    return [
        ("A", "RESEARCH AND DEVELOPMENT"),
        ("AJ", "General Science and Technology R&D Services"),
        ("AJ1", "GENERAL SCIENCE AND TECHNOLOGY R&D SERVICES; GENERAL SCIENCE AND TECHNOLOGY"),
        ("AJ10", "R&D-PHYSICAL SCIENCE"),
        ("AJ11", "GENERAL SCIENCE AND TECHNOLOGY R&D SERVICES; GENERAL SCIENCE AND TECHNOLOGY; BASIC RESEARCH"),
        ("AJ12", "GENERAL SCIENCE AND TECHNOLOGY R&D SERVICES; GENERAL SCIENCE AND TECHNOLOGY; APPLIED RESEARCH"),
        ("AJ2", "R&D- GENERAL SCIENCE/TECHNOLOGY: MATHEMATICAL/COMPUTER SCIENCES"),
        ("AJ20", "R&D-MATH & COMPUTER SCIENCES"),
        ("AJ21", "R&D- GENERAL SCIENCE/TECHNOLOGY: MATHEMATICAL/COMPUTER SCIENCES (BASIC RESEARCH)"),
        ("AJ22", "R&D- GENERAL SCIENCE/TECHNOLOGY: MATHEMATICAL/COMPUTER SCIENCES (APPLIED RESEARCH)"),
        ("AN", "N - Health R&D Services"),
        ("AN1", "HEALTH R&D SERVICES; HEALTH CARE SERVICES"),
        ("AN10", "R&D-MEDICAL"),
        ("AN11", "HEALTH R&D SERVICES; HEALTH CARE SERVICES; BASIC RESEARCH"),
        ("AN12", "HEALTH R&D SERVICES; HEALTH CARE SERVICES; APPLIED RESEARCH"),
        ("AU", "TRANSPORTATION (OBSOLETE GROUP)"),
        ("AU10", "R&D-TRANS OF HAZARD MAT"),
        ("AU11", "R&D-TRANS OF HAZARD MAT-RESEARCH"),
        ("AU12", "R&D-TRANS OF HAZARD MAT-EXPL DEV"),
        ("B", "SPECIAL STUDIES/ANALYSIS - NOT R&D"),
        ("B5", "SPECIAL STUDIES - NOT R&D"),
        ("B502", "SPECIAL STUDIES/ANALYSIS- AIR QUALITY"),
        ("D", "IT AND TELECOM - INFORMATION TECHNOLOGY"),
        ("D3", "IT AND TELECOM SERVICES"),
        ("D302", "IT AND TELECOM- SYSTEMS DEVELOPMENT"),
        ("D399", "IT AND TELECOM- OTHER IT AND TELECOMMUNICATIONS"),
        ("D301", "IT AND TELECOM- FACILITY OPERATION AND MAINTENANCE"),
        ("J", "MAINT, REPAIR, REBUILD EQUIPMENT"),
        ("J0", "MAINT/REPAIR/REBUILD OF EQUIPMENT"),
        ("J015", "MAINT/REPAIR/REBUILD OF EQUIPMENT- AIRCRAFT AND AIRFRAME STRUCTURAL COMPONENTS"),
        ("R", "SUPPORT SVCS (PROF, ADMIN, MGMT)"),
        ("R4", "PROFESSIONAL SERVICES"),
        ("R425", "SUPPORT- PROFESSIONAL: ENGINEERING/TECHNICAL"),
        ("R499", "SUPPORT- PROFESSIONAL: OTHER"),
        ("R408", "SUPPORT- PROFESSIONAL: PROGRAM MANAGEMENT/SUPPORT"),
        ("R410", "PROGRAM EVALUATION/REVIEW/DEVELOPMENT"),  # expired code: still in the table
        ("S", "UTILITIES AND HOUSEKEEPING"),
        ("S2", "HOUSEKEEPING SERVICES"),
        ("S206", "HOUSEKEEPING- GUARD"),
        ("Y", "CONSTRUCTION OF STRUCTURES AND FACILITIES"),
        ("Y1", "CONSTRUCTION OF STRUCTURES AND FACILITIES"),
        ("Y1AA", "CONSTRUCTION OF OFFICE BUILDINGS"),
        ("10", "WEAPONS"),
        ("1005", "GUNS, THROUGH 30MM"),
        ("1010", "GUNS, OVER 30MM UP TO 75MM"),
        ("65", "MEDICAL, DENTAL, AND VETERINARY EQUIPMENT AND SUPPLIES"),
        ("6505", "DRUGS AND BIOLOGICALS"),
        ("6515", "MEDICAL AND SURGICAL INSTRUMENTS, EQUIPMENT, AND SUPPLIES"),
        ("70", "INFORMATION TECHNOLOGY EQUIPMENT"),
        ("7030", "INFORMATION TECHNOLOGY SOFTWARE"),
        ("7010", "INFORMATION TECHNOLOGY EQUIPMENT SYSTEM CONFIGURATION"),
        ("71", "FURNITURE"),
        ("7110", "OFFICE FURNITURE"),
        ("91", "FUELS, LUBRICANTS, OILS, AND WAXES"),
        ("9130", "LIQUID PROPELLANTS AND FUELS, PETROLEUM BASE"),
    ]
