"""Copy-vs-live parity harness for the USAspending contracts copy.

Sends every case in cases.json to the live API (https://api.usaspending.gov)
and to the copy service (POST {COPY_URL}/answer), then compares the two JSON
answers field by field. Standard library + httpx only. Run with `python -I`.

    python -I run_parity.py --copy-url http://127.0.0.1:8090 --out results.json

Live calls are paced to at most one every 2 seconds (the live API has a shared
rate limit). See README.md for the comparison rules and how to read results.
"""

from __future__ import annotations

import argparse
import collections
import datetime as dt
import json
import pathlib
import sys
import time
from typing import Any

import httpx

LIVE_URL = "https://api.usaspending.gov"
USER_AGENT = "1102tools-parity/1.0"
LIVE_MIN_INTERVAL = 2.05  # seconds between live call starts (hard rule: >= 2 s)
LIVE_TIMEOUT = 90.0
COPY_TIMEOUT = 120.0
NUM_TOL = 0.005
MAX_DIFFS = 5
TRUNC = 120

HERE = pathlib.Path(__file__).resolve().parent

_MISSING = object()


# ---------------------------------------------------------------------------
# Live + copy calls
# ---------------------------------------------------------------------------

class LiveBlocked(RuntimeError):
    """The live API's edge answered 403: stop sending requests at once."""


class LiveClient:
    """Live API client with a hard global pace of one call per 2 seconds."""

    def __init__(self) -> None:
        self._client = httpx.Client(
            base_url=LIVE_URL, timeout=LIVE_TIMEOUT,
            headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
        )
        self._last = 0.0
        self.calls = 0

    def _pace(self) -> None:
        wait = self._last + LIVE_MIN_INTERVAL - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        self._last = time.monotonic()

    def _once(self, case: dict[str, Any]) -> tuple[int | None, Any, str | None]:
        self._pace()
        self.calls += 1
        try:
            if case["method"] == "GET":
                r = self._client.get(case["path"], params=case.get("params") or None)
            else:
                r = self._client.post(case["path"], json=case.get("body"),
                                      params=case.get("params") or None)
        except httpx.HTTPError as e:  # timeouts, connection errors
            return None, None, f"{type(e).__name__}: {e}"
        if r.status_code == 403:
            raise LiveBlocked(f"live API returned 403 on {case['path']}: edge block; "
                              f"stopping the run (do not retry)")
        try:
            data = r.json()
        except ValueError:
            data = r.text[:500]
        return r.status_code, data, None

    def call(self, case: dict[str, Any]) -> tuple[int | None, Any, str | None]:
        status, data, err = self._once(case)
        if err is not None or (status is not None and status >= 500):
            time.sleep(10)
            status, data, err = self._once(case)
        return status, data, err

    def close(self) -> None:
        self._client.close()


def call_copy(client: httpx.Client, copy_url: str, case: dict[str, Any]) -> tuple[str, Any]:
    """Returns (kind, value): kind is 'answer', 'pass' or 'error'."""
    req = {
        "method": case["method"], "path": case["path"],
        "params": case.get("params"), "body": case.get("body"),
    }
    try:
        r = client.post(copy_url.rstrip("/") + "/answer", json=req)
    except httpx.HTTPError as e:
        return "error", f"{type(e).__name__}: {e}"
    if r.status_code != 200:
        return "error", f"HTTP {r.status_code}: {r.text[:300]}"
    try:
        data = r.json()
    except ValueError:
        return "error", f"non-JSON copy reply: {r.text[:300]}"
    if isinstance(data, dict) and "pass" in data:
        return "pass", {"reason": data.get("pass")}
    if isinstance(data, dict) and "answer" in data:
        return "answer", data
    return "error", f"copy reply has neither 'answer' nor 'pass': {str(data)[:300]}"


# ---------------------------------------------------------------------------
# Comparison
# ---------------------------------------------------------------------------

def _short(v: Any) -> Any:
    if isinstance(v, str) and len(v) > TRUNC:
        return v[:TRUNC] + f"...(+{len(v) - TRUNC} chars)"
    if isinstance(v, (dict, list)):
        s = json.dumps(v, sort_keys=False)
        return s if len(s) <= TRUNC else s[:TRUNC] + f"...(+{len(s) - TRUNC} chars)"
    return v


def _jtype(v: Any) -> str:
    if v is None:
        return "null"
    if isinstance(v, bool):
        return "boolean"
    if isinstance(v, (int, float)):
        return "number"
    if isinstance(v, str):
        return "string"
    if isinstance(v, list):
        return "array"
    if isinstance(v, dict):
        return "object"
    return type(v).__name__


class Comparer:
    def __init__(self, sort_field: str | None, ignore_agency_ids: bool) -> None:
        self.sort_field = sort_field
        self.ignore_agency_ids = ignore_agency_ids
        self.diffs: list[dict[str, Any]] = []
        self.total = 0

    def _add(self, path: str, live: Any, copy: Any, why: str) -> None:
        self.total += 1
        if len(self.diffs) < MAX_DIFFS:
            live_v = "<missing>" if live is _MISSING else _short(live)
            copy_v = "<missing>" if copy is _MISSING else _short(copy)
            self.diffs.append({"path": path, "why": why, "live": live_v, "copy": copy_v})

    def _ignored(self, key: str, parent_path: str, live_v: Any) -> bool:
        if key == "internal_id":
            return True
        if key in ("id", "award_id", "parent_award_id") and (live_v is None or
                                          (isinstance(live_v, int) and not isinstance(live_v, bool))):
            return True
        if key == "last_record_unique_id" and parent_path.endswith("page_metadata"):
            return True
        if self.ignore_agency_ids and key in ("awarding_agency_id", "funding_agency_id"):
            return True
        return False

    def compare(self, live: Any, copy: Any, path: str = "$") -> None:
        lt, ct = _jtype(live), _jtype(copy)
        if lt != ct:
            self._add(path, live, copy, f"type {lt} vs {ct}")
            return
        if lt == "object":
            self._compare_obj(live, copy, path)
        elif lt == "array":
            self._compare_list(live, copy, path)
        elif lt == "number":
            if abs(float(live) - float(copy)) > NUM_TOL:
                self._add(path, live, copy, "number")
        elif live != copy:
            self._add(path, live, copy, "value")

    def _compare_obj(self, live: dict, copy: dict, path: str) -> None:
        lk, ck = list(live.keys()), list(copy.keys())
        if lk != ck:
            missing = [k for k in lk if k not in copy]
            extra = [k for k in ck if k not in live]
            if missing or extra:
                self._add(path, {"missing_in_copy": missing}, {"extra_in_copy": extra}, "keys")
            else:
                self._add(path, lk, ck, "key order")
        for k in lk:
            if k not in copy:
                continue
            sub = f"{path}.{k}"
            if self._ignored(k, path, live[k]):
                continue
            if k == "last_record_sort_value":
                lv = None if live[k] is None else str(live[k])
                cv = None if copy[k] is None else str(copy[k])
                if lv != cv:
                    self._add(sub, live[k], copy[k], "sort value (as string)")
                continue
            self.compare(live[k], copy[k], sub)

    def _sort_key(self, row: Any) -> Any:
        if isinstance(row, dict) and self.sort_field in row:
            v = row[self.sort_field]
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                return ("n", round(float(v), 2))
            return ("v", json.dumps(v))
        return _MISSING

    def _quiet_equal(self, a: Any, b: Any, path: str) -> bool:
        sub = Comparer(self.sort_field, self.ignore_agency_ids)
        sub.compare(a, b, path)
        return sub.total == 0

    def _compare_list(self, live: list, copy: list, path: str) -> None:
        if len(live) != len(copy):
            self._add(path + ".length", len(live), len(copy), "list length")
        n = min(len(live), len(copy))
        tie_ok = self.sort_field is not None and path in ("$.results", "$.children")
        i = 0
        while i < n:
            key = self._sort_key(live[i]) if tie_ok else _MISSING
            if key is _MISSING:
                self.compare(live[i], copy[i], f"{path}[{i}]")
                i += 1
                continue
            j = i + 1
            while j < n and self._sort_key(live[j]) == key:
                j += 1
            if j - i == 1:
                self.compare(live[i], copy[i], f"{path}[{i}]")
                i = j
                continue
            # Tied group live[i:j]: compare as a multiset against copy[i:j].
            pool = list(range(i, j))
            unmatched = []
            for li in range(i, j):
                hit = next((ci for ci in pool
                            if self._quiet_equal(live[li], copy[ci], f"{path}[{li}]")), None)
                if hit is None:
                    unmatched.append(li)
                else:
                    pool.remove(hit)
            for li, ci in zip(unmatched, pool):
                self.compare(live[li], copy[ci], f"{path}[{li}~{ci}]")
            i = j


def compare_answers(live: Any, copy: Any, sort_field: str | None,
                    ignore_agency_ids: bool) -> Comparer:
    c = Comparer(sort_field, ignore_agency_ids)
    c.compare(live, copy)
    # Top-level messages must be equal (already covered by the walk; make the
    # rule explicit in case either side omits the key).
    if isinstance(live, dict) and isinstance(copy, dict):
        if live.get("messages", _MISSING) is not _MISSING or copy.get("messages", _MISSING) is not _MISSING:
            if live.get("messages") != copy.get("messages") and not any(
                    d["path"].startswith("$.messages") for d in c.diffs):
                c._add("$.messages", live.get("messages", _MISSING), copy.get("messages", _MISSING),
                       "messages differ")
    return c


def rows_after_cutoff(live: Any, cutoff: str) -> int:
    """Rows in the live answer last modified after the copy's data cutoff."""
    rows = live.get("results") if isinstance(live, dict) else None
    if not isinstance(rows, list):
        return 0
    n = 0
    for r in rows:
        if isinstance(r, dict):
            for k in ("Last Modified Date", "last_modified_date", "action_date", "Action Date"):
                v = r.get(k)
                if isinstance(v, str) and v[:10] > cutoff:
                    n += 1
                    break
    return n


# ---------------------------------------------------------------------------
# Run
# ---------------------------------------------------------------------------

def run_case(case: dict[str, Any], live: LiveClient, copy_client: httpx.Client,
             args: argparse.Namespace) -> dict[str, Any]:
    expect = case.get("expect", "answer")
    out: dict[str, Any] = {
        "id": case["id"], "endpoint": case["endpoint"], "expect": expect,
        "needs_recent": bool(case.get("needs_recent")),
    }
    kind, copy_val = call_copy(copy_client, args.copy_url, case)
    if kind == "error":
        out.update(status="COPY_ERROR", ok=False, detail=copy_val)
        if args.no_live:
            return out
        # Still record what live says, so a broken copy run shows the case is sound.
        status, live_data, err = live.call(case)
        out["live_status"] = err or status
        if isinstance(live_data, dict) and isinstance(live_data.get("results"), list):
            out["live_rows"] = len(live_data["results"])
        return out
    if kind == "pass":
        ok = expect == "pass"
        out.update(status="PASS-THROUGH", ok=ok, pass_reason=copy_val["reason"])
        if not ok:
            out["detail"] = "copy passed a case it is expected to answer"
        return out

    copy_answer = copy_val.get("answer")
    out["data_date"] = copy_val.get("data_date")
    if args.no_live:
        out.update(status="NOT_COMPARED", ok=False, detail="--no-live: copy answered, not compared")
        return out
    status, live_data, err = live.call(case)
    if err is not None or status != 200:
        out.update(status="LIVE_ERROR", ok=False,
                   detail=err or f"live HTTP {status}: {_short(live_data)}")
        return out
    cmp = compare_answers(live_data, copy_answer, case.get("sort_field"), args.ignore_agency_ids)
    if cmp.total:
        # Data may have changed between calls: re-run the live call once.
        status2, live2, err2 = live.call(case)
        if err2 is None and status2 == 200:
            cmp2 = compare_answers(live2, copy_answer, case.get("sort_field"), args.ignore_agency_ids)
            if cmp2.total == 0:
                cmp, live_data = cmp2, live2
                out["note"] = "matched after re-running the live call"
            else:
                cmp, live_data = cmp2, live2
    if cmp.total == 0:
        out.update(status="MATCH", ok=True)
        if expect == "pass":
            out["note"] = "copy answered (and matched) a case expected to pass through"
    else:
        out.update(status="MISMATCH", ok=False, diff_count=cmp.total, diffs=cmp.diffs)
        late = rows_after_cutoff(live_data, args.copy_through)
        if late:
            out["live_rows_after_copy_cutoff"] = late
    return out


def _field_of(path: str) -> str:
    """'$.results[3].Award Amount' -> 'results[].Award Amount'."""
    import re
    p = re.sub(r"\[[^\]]*\]", "[]", path)
    return p[2:] if p.startswith("$.") else p


def summarize(results: list[dict[str, Any]]) -> str:
    by_ep: dict[str, list[dict[str, Any]]] = collections.OrderedDict()
    for r in results:
        by_ep.setdefault(r["endpoint"], []).append(r)
    lines = ["# Copy parity summary", "",
             f"Run: {dt.datetime.now().isoformat(timespec='seconds')}", "",
             "| Endpoint | Cases | Matched | Pass-through (ok) | Failed | Top differing fields |",
             "|---|---:|---:|---:|---:|---|"]
    tot = collections.Counter()
    for ep, rs in by_ep.items():
        matched = sum(1 for r in rs if r["status"] == "MATCH")
        pt_ok = sum(1 for r in rs if r["status"] == "PASS-THROUGH" and r["ok"])
        failed = sum(1 for r in rs if not r["ok"])
        fields = collections.Counter()
        for r in rs:
            for d in r.get("diffs", []):
                fields[_field_of(d["path"])] += 1
            if r["status"] in ("COPY_ERROR", "LIVE_ERROR", "NOT_COMPARED") or (r["status"] == "PASS-THROUGH" and not r["ok"]):
                fields[f"<{r['status']}>"] += 1
        top = ", ".join(f"`{f}` ({n})" for f, n in fields.most_common(4)) or "-"
        lines.append(f"| `{ep}` | {len(rs)} | {matched} | {pt_ok} | {failed} | {top} |")
        tot.update(cases=len(rs), matched=matched, pt=pt_ok, failed=failed)
    lines.append(f"| **Total** | {tot['cases']} | {tot['matched']} | {tot['pt']} | {tot['failed']} | |")
    fails = [r for r in results if not r["ok"]]
    if fails:
        lines += ["", "## Failed cases (first 25)", ""]
        for r in fails[:25]:
            extra = ""
            if r.get("diffs"):
                d = r["diffs"][0]
                extra = f" first diff `{d['path']}`: live={d['live']!r} copy={d['copy']!r}"
            elif r.get("detail"):
                extra = f" {str(r['detail'])[:160]}"
            if r.get("live_rows_after_copy_cutoff"):
                extra += f" (live rows modified after copy cutoff: {r['live_rows_after_copy_cutoff']})"
            lines.append(f"- `{r['id']}` {r['status']}{extra}")
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--copy-url", required=True, help="Base URL of the copy service")
    ap.add_argument("--cases", default=str(HERE / "cases.json"))
    ap.add_argument("--only", action="append", default=[],
                    help="Run only cases whose endpoint contains this substring (repeatable)")
    ap.add_argument("--case", action="append", default=[], help="Run only this case id (repeatable)")
    ap.add_argument("--limit", type=int, default=0, help="Run at most N cases")
    ap.add_argument("--skip-recent", action="store_true",
                    help="Skip cases marked needs_recent (FY2024+ data)")
    ap.add_argument("--ignore-agency-ids", action="store_true",
                    help="Ignore awarding_agency_id / funding_agency_id values")
    ap.add_argument("--copy-through", default="2023-09-30",
                    help="Last date the copy holds; used only to annotate mismatches")
    ap.add_argument("--no-live", action="store_true",
                    help="Call only the copy (no live requests); nothing is compared")
    ap.add_argument("--out", default=str(HERE / "results.json"))
    args = ap.parse_args(argv)

    cases = json.loads(pathlib.Path(args.cases).read_text())["cases"]
    if args.only:
        cases = [c for c in cases if any(s in c["endpoint"] for s in args.only)]
    if args.case:
        cases = [c for c in cases if c["id"] in args.case]
    if args.skip_recent:
        cases = [c for c in cases if not c.get("needs_recent")]
    if args.limit:
        cases = cases[: args.limit]

    live = LiveClient()
    copy_client = httpx.Client(timeout=COPY_TIMEOUT, headers={"User-Agent": USER_AGENT})
    results = []
    stopped = None
    started = time.monotonic()
    try:
        for n, case in enumerate(cases, 1):
            r = run_case(case, live, copy_client, args)
            results.append(r)
            print(f"[{n}/{len(cases)}] {r['status']:<13} {case['id']}", file=sys.stderr, flush=True)
    except KeyboardInterrupt:
        print("interrupted; writing partial results", file=sys.stderr)
    except LiveBlocked as e:
        print(f"STOPPED: {e}; writing partial results", file=sys.stderr)
        stopped = str(e)
    finally:
        live.close()
        copy_client.close()

    out = pathlib.Path(args.out)
    out.write_text(json.dumps({
        "run_at": dt.datetime.now().isoformat(timespec="seconds"),
        "copy_url": args.copy_url, "cases_file": args.cases,
        "live_calls": live.calls, "seconds": round(time.monotonic() - started, 1),
        "stopped": stopped,
        "results": results,
    }, indent=2) + "\n")
    summary = summarize(results)
    out.with_suffix(".md").write_text(summary)
    print(summary)
    if stopped:
        print(f"Run stopped early: {stopped}")
        return 2
    return 0 if all(r["ok"] for r in results) else 1


if __name__ == "__main__":
    sys.exit(main())
