#!/usr/bin/env python3
"""Checks that Cloudflare's backup of the SAM.gov data matches this server's copy (sam-copy-match.timer).

Each side loads SAM.gov's daily file by itself (sam-history-sync here, the sam-opportunities-load workflow
for D1), and nobody reads the backup until this server is off, so a bad backup would go unnoticed. After both
have finished, this compares them, cheapest question first:

  1. The hash of the file each side loaded, and its load times: one small query. Nothing new since the last
     match: done.
  2. One fingerprint of all notices (a sum over their row hashes), worked out by each side: one query.
     Attachments: the checksums R2 lists, against this server's files; nothing is downloaded.
  3. Only when those differ: which notices. D1 is then told to load the file again, and attachments R2 is
     missing are uploaded from here.

A side still loading, or on another day's file, is waited for. The run fails (and copy-health alerts) only
when the two have not matched for ALERT_AFTER_SECONDS. The result is in copy-match.json.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

NOTICES_D1_ID = "8875076f-cbb2-4ce8-9ea1-b152323fbbb0"
DB_DIR = Path(os.environ.get("SAM_COPY_DIR", "/var/lib/sam-history/db"))
RESULT = Path(os.environ.get("SAM_COPY_MATCH_RESULT", "/var/lib/sam-history/copy-match.json"))
API = "https://api.cloudflare.com/client/v4/accounts"
WAITING_FOR_R2 = "waiting for R2"  # sam-attachments-sync has saved it here and will upload it itself
RELOAD = "reload asked by sam-copy-match"
ALERT_AFTER_SECONDS = 9 * 3600  # both load every two hours: time for a late load, a reload and another try
MAX_UPLOADS = 400  # Cloudflare's API allows 1,200 requests per 5 minutes for the whole account

STAMPS_SQL = ("SELECT key, value FROM load_status WHERE key IN "
              "('source_sha256', 'file_date', 'loaded_at', 'archive_loaded_stamp', 'loading_started_at', 'load_incomplete')")


def _digits(start: int) -> str:
    """SQL for ten hex digits of row_hash as a number. A sum of these does not depend on row order."""
    return " + ".join(f"(instr('0123456789abcdef', substr(row_hash, {start + i}, 1)) - 1) * {16 ** (9 - i)}" for i in range(10))


# Text, because the sums are larger than JSON numbers keep exactly.
FINGERPRINT_SQL = (f"SELECT COUNT(*) AS notices, CAST(SUM({_digits(1)}) AS TEXT) AS a, CAST(SUM({_digits(11)}) AS TEXT) AS b, "
                   "(SELECT COUNT(*) FROM opportunities_fts_docsize) AS searchable FROM opportunities")
HASHES_SQL = "SELECT rowid AS id, notice_id, row_hash FROM opportunities WHERE rowid > ? ORDER BY rowid LIMIT 20000"


def request(url: str, token: str, body: bytes | None = None, method: str | None = None, content_type: str = "application/json") -> dict:
    headers = {"Authorization": f"Bearer {token}"}
    if body is not None:
        headers["Content-Type"] = content_type
    for attempt in range(3):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, data=body, headers=headers, method=method), timeout=60) as r:
                data = json.loads(r.read() or b"{}")
            if not data.get("success"):
                raise RuntimeError(f"Cloudflare refused: {data.get('errors')}")
            return data
        except (urllib.error.URLError, TimeoutError, ConnectionError):
            if attempt == 2:
                raise
            time.sleep(2 * 2 ** attempt)
    raise AssertionError("unreachable")


class Cloudflare:
    def __init__(self) -> None:
        self.base = f"{API}/{os.environ['CLOUDFLARE_ACCOUNT_ID']}"
        self.objects = f"{self.base}/r2/buckets/{os.environ.get('R2_BUCKET', '1102tools-sam-attachments')}/objects"

    def query(self, sql: str, params: list | None = None) -> list[dict]:
        body = json.dumps({"sql": sql, "params": params or []}).encode()
        return request(f"{self.base}/d1/database/{NOTICES_D1_ID}/query", os.environ["CLOUDFLARE_D1_TOKEN"], body)["result"][0]["results"]

    def checksums(self) -> dict[str, str]:
        out, cursor = {}, ""
        while True:
            page = request(self.objects + "?" + urllib.parse.urlencode({"per_page": 1000, **({"cursor": cursor} if cursor else {})}),
                           os.environ["CLOUDFLARE_API_TOKEN"])
            out.update((o["key"], o["etag"].strip('"')) for o in page["result"])
            info = page.get("result_info") or {}
            cursor = info.get("cursor") or ""
            if not cursor or not info.get("is_truncated"):
                return out

    def upload(self, key: str, body: bytes) -> None:
        request(f"{self.objects}/{urllib.parse.quote(key, safe='/')}", os.environ["CLOUDFLARE_API_TOKEN"], body, "PUT", "application/gzip")


def local(name: str):
    def query(sql: str, params: list | None = None) -> list[dict]:
        con = sqlite3.connect(f"file:{DB_DIR / name}?mode=ro", uri=True, timeout=30.0)
        try:
            cur = con.execute(sql, params or [])
            cols = [d[0] for d in cur.description]
            return [dict(zip(cols, row)) for row in cur]
        finally:
            con.close()
    return query


def attachments_running() -> bool:
    return subprocess.run(["systemctl", "show", "-p", "ActiveState", "--value", "sam-attachments-sync.service"],
                          capture_output=True, text=True, timeout=10).stdout.strip() == "activating"


def hashes(query) -> dict[str, str]:
    out, last = {}, 0
    while True:
        page = query(HASHES_SQL, [last])
        out.update((r["notice_id"], r["row_hash"]) for r in page)
        if len(page) < 20000:
            return out
        last = page[-1]["id"]


def check_notices(here, there, last: dict) -> dict:
    """{"state": match | waiting | repairing, ...}"""
    ours = {r["key"]: json.loads(r["value"]) for r in here(STAMPS_SQL)}
    theirs = {r["key"]: json.loads(r["value"]) for r in there(STAMPS_SQL)}
    base = {"file_date": ours.get("file_date")}
    if "loading_started_at" in theirs or "load_incomplete" in theirs:
        return {**base, "state": "waiting", "why": "Cloudflare is still loading"}
    if theirs.get("source_sha256") == RELOAD:
        return {**base, "state": "repairing", "why": "Cloudflare has been asked to load the file again"}
    if ours.get("source_sha256") != theirs.get("source_sha256"):
        return {**base, "state": "waiting", "why": f"the server has the {ours.get('file_date')} file, Cloudflare the {theirs.get('file_date')} file"}
    if ours.get("archive_loaded_stamp") != theirs.get("archive_loaded_stamp"):
        return {**base, "state": "waiting", "why": "Cloudflare does not have the archive's newest totals yet"}
    seen = [ours.get("loaded_at"), theirs.get("loaded_at")]
    if last.get("state") == "match" and last.get("seen") == seen:
        return last
    a, b = here(FINGERPRINT_SQL)[0], there(FINGERPRINT_SQL)[0]
    if {r["key"]: json.loads(r["value"]) for r in there(STAMPS_SQL)} != theirs or {r["key"]: json.loads(r["value"]) for r in here(STAMPS_SQL)} != ours:
        return {**base, "state": "waiting", "why": "a new load started during the check"}
    if a == b and a["searchable"] == a["notices"]:
        return {**base, "state": "match", "seen": seen, "notices": a["notices"], "fingerprint": f"{int(a['a']):x}{int(a['b']):x}"[-12:]}
    mine, cf = hashes(here), hashes(there)
    diff = {"missing": len(mine.keys() - cf.keys()), "extra": len(cf.keys() - mine.keys()),
            "changed": sum(1 for k in mine.keys() & cf.keys() if mine[k] != cf[k]),
            "searchable_here": a["searchable"], "searchable_there": b["searchable"]}
    there("UPDATE load_status SET value = ? WHERE key = 'source_sha256'", [json.dumps(RELOAD)])
    examples = sorted((mine.keys() ^ cf.keys()) | {k for k in mine.keys() & cf.keys() if mine[k] != cf[k]})[:5]
    return {**base, "state": "repairing", "why": "Cloudflare's notices differ; it has been asked to load the file again", "diff": diff, "examples": examples}


def check_attachments(here, cloud, last: dict) -> dict:
    """R2's checksums against this server's files; what R2 is missing is uploaded."""
    if attachments_running():
        return {**last, "state": last.get("state") or "waiting", "why": "new attachments are being read"}
    status = here("SELECT body FROM objects WHERE key = '_status.json'")
    seen = json.loads(status[0]["body"]).get("changed_at") if status else None
    if last.get("state") == "match" and last.get("seen") == seen:
        return last
    ours = {r["key"]: hashlib.md5(r["body"]).hexdigest() for r in here(
        "SELECT key, body FROM objects WHERE key <> '_status.json' AND body IS NOT NULL AND updated_at <> ?", [WAITING_FOR_R2])}
    theirs = cloud.checksums()
    wrong = sorted(k for k, v in ours.items() if theirs.get(k) != v)
    extra = len(theirs.keys() - ours.keys() - {"_status.json"})
    if not wrong:
        return {"state": "match", "seen": seen, "attachments": len(ours), "only_on_cloudflare": extra}
    for key in wrong[:MAX_UPLOADS]:
        cloud.upload(key, here("SELECT body FROM objects WHERE key = ?", [key])[0]["body"])
    return {"state": "repairing", "why": f"{len(wrong)} attachment files were missing or different on Cloudflare; uploaded from the server"}


def run(here_notices, here_attachments, cloud, result: Path = RESULT, now: dt.datetime | None = None) -> int:
    now = now or dt.datetime.now(dt.timezone.utc)
    try:
        last = json.loads(result.read_text())
    except (OSError, ValueError):
        last = {}
    out = {"checked_at": now.isoformat(timespec="seconds")}
    for name, check in (("notices", lambda p: check_notices(here_notices, cloud.query, p)),
                        ("attachments", lambda p: check_attachments(here_attachments, cloud, p))):
        try:
            out[name] = check(last.get(name) or {})
        except Exception as exc:  # noqa: BLE001 - one side's trouble must not hide the other's answer
            out[name] = {"state": "waiting", "why": f"the check could not finish: {type(exc).__name__}: {str(exc)[:200]}"}
    good = all(out[n]["state"] == "match" for n in ("notices", "attachments"))
    out["matched_at"] = out["checked_at"] if good else last.get("matched_at") or out["checked_at"]
    tmp = result.with_suffix(".tmp")
    tmp.write_text(json.dumps(out, indent=2))
    os.chmod(tmp, 0o644)
    os.replace(tmp, result)
    print(json.dumps(out), flush=True)
    if (now - dt.datetime.fromisoformat(out["matched_at"])).total_seconds() > ALERT_AFTER_SECONDS:
        print(f"Cloudflare's backup has not matched since {out['matched_at']}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(run(local("sam-notices.sqlite"), local("sam-attachments.sqlite"), Cloudflare()))
