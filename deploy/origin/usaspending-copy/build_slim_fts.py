"""Build the slim keyword index for a USAspending copy base, or check an existing one.

Reads <data>/<base>/fts.sqlite (load.py's FTS5 index, content stored) read-only and writes
<hot>/<base>/fts-slim.sqlite: the same columns and tokenizer as a contentless FTS5 table (content='',
columnsize=0, detail=full) merged to one segment, plus slim_meta(base, src_rows, built_at). Queries only read
rowids, so it answers every MATCH the same while being about a third of the size. server.py's _fts_path uses it
when slim_meta names the base and src_rows equals base.json's awards.

Build: written as fts-slim.sqlite.tmp (automerge off while filling, one 'optimize' at the end), then checked
(rows written == base.json awards == rows read; identical rowids for ~20 sample queries against the source),
then renamed into place. A failed check leaves the .tmp file and exits 1.

Usage: python build_slim_fts.py --data DIR --hot DIR --base NAME [--verify-only] [--samples 20]
Run it at low priority beside production (nice -n 15 ionice -c3) with SQLITE_TMPDIR on the fast disk.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import sqlite3
import sys
import time

COLUMNS = ("recipient_name", "naics_description", "psc_description", "psc_code", "description", "tx_descriptions",
           "recipient_ids")
DEFAULT_TOKENIZE = "unicode61 remove_diacritics 2"  # load.py build_fts
SAMPLE_LIMIT = 20_001


def log(msg: str) -> None:
    print(f"[{dt.datetime.now():%H:%M:%S}] {msg}", flush=True)


def ro(path: str) -> sqlite3.Connection:
    return sqlite3.connect(f"file:{path}?mode=ro", uri=True)


def base_awards(data: str, base: str) -> int | None:
    with open(os.path.join(data, base, "base.json")) as f:
        n = json.load(f).get("awards")
    return int(n) if n is not None else None


def source_tokenize(src: sqlite3.Connection) -> str:
    sql = src.execute("SELECT sql FROM sqlite_master WHERE name = 'award_text'").fetchone()
    if not sql:
        raise SystemExit("source has no award_text table")
    m = re.search(r"tokenize\s*=\s*'([^']*)'", sql[0])
    return m.group(1) if m else "unicode61"  # FTS5's default when load.py named none


def build(src_path: str, tmp: str, base: str, tokenize: str, batch: int) -> int:
    for p in (tmp, tmp + "-journal"):
        if os.path.exists(p):
            os.remove(p)
    src = ro(src_path)
    db = sqlite3.connect(tmp)
    db.execute("PRAGMA journal_mode=OFF")
    db.execute("PRAGMA synchronous=OFF")
    db.execute("PRAGMA cache_size=-262144")  # 256 MB
    db.execute(f"CREATE VIRTUAL TABLE award_text USING fts5({', '.join(COLUMNS)}, "
               f"tokenize='{tokenize}', detail=full, content='', columnsize=0)")
    db.execute("INSERT INTO award_text(award_text, rank) VALUES('automerge', 0)")
    insert = f"INSERT INTO award_text(rowid, {', '.join(COLUMNS)}) VALUES ({', '.join('?' * (len(COLUMNS) + 1))})"
    read = (f"SELECT rowid, {', '.join(COLUMNS)} FROM award_text WHERE rowid > ? ORDER BY rowid LIMIT {int(batch)}")
    last, n, t0, next_log = -(2 ** 63), 0, time.time(), time.time() + 300
    while True:
        rows = src.execute(read, (last,)).fetchall()
        if not rows:
            break
        db.executemany(insert, rows)
        db.commit()
        last = rows[-1][0]
        n += len(rows)
        if time.time() >= next_log:
            log(f"slim: {n:,} rows ({time.time() - t0:.0f}s)")
            next_log = time.time() + 300
    src.close()
    log(f"slim: {n:,} rows filled in {time.time() - t0:.0f}s; optimizing")
    t1 = time.time()
    db.execute("INSERT INTO award_text(award_text) VALUES('optimize')")
    db.commit()
    log(f"slim: optimize {time.time() - t1:.0f}s")
    db.execute("CREATE TABLE slim_meta(base TEXT, src_rows INTEGER, built_at TEXT)")
    db.execute("INSERT INTO slim_meta VALUES (?, ?, ?)", (base, n, time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())))
    db.commit()
    db.close()
    os.chmod(tmp, 0o644)
    return n


def sample_queries(src: sqlite3.Connection, samples: int) -> list[tuple[int, str]]:
    """(rowid, FTS5 query) pairs spread evenly over the source's rowids, shaped like server.py's queries:
    a recipient-column phrase with a prefix, a keyword phrase, and a single long-word prefix."""
    # ORDER BY rowid LIMIT 1, not min()/max(): FTS5 answers those with a full scan of the table.
    first = src.execute("SELECT rowid FROM award_text ORDER BY rowid LIMIT 1").fetchone()
    last = src.execute("SELECT rowid FROM award_text ORDER BY rowid DESC LIMIT 1").fetchone()
    if not first or not last:
        return []
    lo, hi = first[0], last[0]
    out: list[tuple[int, str]] = []
    step = max(1, (hi - lo) // max(1, samples - 1))
    at = lo
    tries = 0
    while len(out) < samples and at <= hi and tries < samples * 20:
        tries += 1
        row = src.execute("SELECT rowid, recipient_name, description, tx_descriptions FROM award_text "
                          "WHERE rowid >= ? ORDER BY rowid LIMIT 1", (at,)).fetchone()
        if not row:
            break
        at = row[0] + step
        rid, name, desc, txd = row
        name_t = re.findall(r"[0-9A-Za-z]+", name or "")
        text_t = re.findall(r"[0-9A-Za-z]+", desc or txd or "")
        kind = len(out) % 3
        q = None
        if kind == 0 and name_t:
            q = '{recipient_name recipient_ids} : "' + " ".join(name_t[:3]) + '"*'
        elif kind == 1 and len(text_t) >= 2:
            q = '"' + " ".join(text_t[:3]) + '"'
        elif kind == 2:
            longest = max((t for t in text_t + name_t), key=len, default="")
            if len(longest) >= 5:
                q = '"' + longest + '"*'
        if q is None and name_t:
            q = '"' + " ".join(name_t[:3]) + '"'
        if q:
            out.append((rid, q))
    return out


def verify(src_path: str, slim_path: str, base: str, awards: int | None, samples: int,
           written: int | None = None) -> tuple[bool, dict]:
    report: dict = {"base": base, "slim": slim_path, "awards": awards}
    problems: list[str] = []
    try:
        slim = ro(slim_path)
        meta = slim.execute("SELECT base, src_rows FROM slim_meta").fetchone()
        sql = slim.execute("SELECT sql FROM sqlite_master WHERE name = 'award_text'").fetchone()
    except sqlite3.Error as e:
        return False, {**report, "problems": [f"unreadable: {e}"]}
    report["meta"] = list(meta) if meta else None
    if not meta or meta[0] != base:
        problems.append(f"slim_meta names {meta[0] if meta else None}, not {base}")
    if awards is None or not meta or meta[1] != awards:
        problems.append(f"slim_meta src_rows {meta[1] if meta else None} != base.json awards {awards}")
    if written is not None and written != awards:
        problems.append(f"rows written {written} != base.json awards {awards}")
    if not sql or "content=''" not in sql[0].replace('"', "'"):
        problems.append("award_text is not contentless")
    src = ro(src_path)
    checked, nonempty, mismatched = 0, 0, []
    for rid, q in sample_queries(src, samples):
        a = [r[0] for r in src.execute("SELECT rowid FROM award_text WHERE award_text MATCH ? LIMIT ?",
                                       (q, SAMPLE_LIMIT)).fetchall()]
        b = [r[0] for r in slim.execute("SELECT rowid FROM award_text WHERE award_text MATCH ? LIMIT ?",
                                        (q, SAMPLE_LIMIT)).fetchall()]
        checked += 1
        nonempty += bool(a)
        if a != b:
            mismatched.append({"query": q, "source": len(a), "slim": len(b)})
        elif len(a) < SAMPLE_LIMIT and rid not in a:
            mismatched.append({"query": q, "missing_sample_rowid": rid})
    src.close()
    slim.close()
    report.update(sample_queries=checked, sample_nonempty=nonempty)
    if mismatched:
        problems.append(f"{len(mismatched)} of {checked} sample queries differ: {mismatched[:3]}")
    if awards and checked < min(samples, 5):
        problems.append(f"only {checked} sample queries could be made")
    if awards and checked and not nonempty:
        problems.append("every sample query matched nothing in the source")
    report["problems"] = problems
    return not problems, report


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--data", required=True, help="directory holding <base>/fts.sqlite and <base>/base.json")
    ap.add_argument("--hot", required=True, help="directory to write <base>/fts-slim.sqlite under")
    ap.add_argument("--base", required=True)
    ap.add_argument("--samples", type=int, default=20)
    ap.add_argument("--batch", type=int, default=50_000)
    ap.add_argument("--verify-only", action="store_true", help="check the existing fts-slim.sqlite; build nothing")
    a = ap.parse_args(argv)

    src = os.path.join(a.data, a.base, "fts.sqlite")
    out_dir = os.path.join(a.hot, a.base)
    final = os.path.join(out_dir, "fts-slim.sqlite")
    awards = base_awards(a.data, a.base)
    if a.verify_only:
        if not os.path.exists(final):
            print(json.dumps({"ok": False, "problems": ["missing"], "slim": final}), flush=True)
            return 1
        ok, report = verify(src, final, a.base, awards, a.samples)
        print(json.dumps({"ok": ok, **report}), flush=True)
        return 0 if ok else 1

    os.makedirs(out_dir, exist_ok=True)
    tmp = final + ".tmp"
    t0 = time.time()
    s = ro(src)
    tokenize = source_tokenize(s)
    s.close()
    log(f"slim: building {final} from {src} (tokenize='{tokenize}', base.json awards={awards:,})"
        if awards is not None else f"slim: building {final} (base.json has no awards count)")
    n = build(src, tmp, a.base, tokenize, a.batch)
    ok, report = verify(src, tmp, a.base, awards, a.samples, written=n)
    print(json.dumps({"ok": ok, **report}), flush=True)
    if not ok:
        log("slim: check failed; leaving fts-slim.sqlite.tmp in place")
        return 1
    os.replace(tmp, final)
    log(f"slim: done in {time.time() - t0:.0f}s: {final} ({os.path.getsize(final) / 1e9:.2f} GB)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
