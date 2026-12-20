// The eCFR server on the origin server (deploy/origin/compose.yaml, service
// ecfr): the Worker's own code (src/worker.ts) over a local SQLite copy of the
// eCFR, built and kept fresh by scripts/load_ecfr.py with the same schema as D1
// (schema.sql). The copy answers current text; anything it can't answer goes
// from here straight to ecfr.gov (src/live.ts). The Worker sends every call
// here first and becomes a pure pass-through to ecfr.gov only when this server
// is down. Per-address limits are applied by the Worker, not here.
// find_recent_changes and get_corrections answer from the saved lists beside
// the copy (ECFR_LISTS_FILE, written by `load_ecfr.py lists`; src/lists.ts)
// while they are fresh.
//
//   ECFR_COPY_DB=/data/ecfr.sqlite RELEASE_SHA=<sha> node src/origin.ts
import {statSync, readFileSync} from "node:fs";
import {ADMIT_ALL, MemoryCache, SqliteCopy, cacheBytes, releaseSha, serveOrigin, sqliteD1} from "../../shared/origin-node.ts";
import type {SavedLists} from "./lists.ts";
import {makeLiveBackend} from "./live.ts";
import {parseJson} from "./pyjson.ts";
import type {Env} from "./rpc.ts";
import {makeWorker} from "./worker.ts";

export {MemoryCache, sqliteD1};

// How often the lists file is checked for a newer one.
const LISTS_CHECK_MS = 10_000;

/** The saved lists in `path`, read again when the file is replaced; null while
 * it is missing or unreadable (both tools then go to ecfr.gov). */
export function savedListsFile(path: string, clock: () => number = Date.now): () => SavedLists | null {
  let lists: SavedLists | null = null;
  let seen = "";
  let checked = -Infinity;
  return () => {
    const now = clock();
    if (now - checked < LISTS_CHECK_MS) return lists;
    checked = now;
    try {
      const {ino, mtimeMs, size} = statSync(path);
      const stamp = `${ino}:${mtimeMs}:${size}`;
      if (stamp !== seen) {
        seen = stamp;
        lists = null;
        lists = parseJson(readFileSync(path, "utf8")) as SavedLists;
      }
    } catch {
      seen = "";
      lists = null;
    }
    return lists;
  };
}

if (import.meta.main) {
  const copy = new SqliteCopy(process.env.ECFR_COPY_DB ?? "/data/ecfr.sqlite");
  const env = {
    DB: sqliteD1(() => copy.get()),
    REQUEST_LIMITER: ADMIT_ALL,
    RELEASE_SHA: releaseSha(),
    // Answers keyed by tool, arguments and copy version (src/rpc.ts).
    ANSWER_CACHE: new MemoryCache(cacheBytes(128)),
    LISTS: savedListsFile(process.env.ECFR_LISTS_FILE ?? "/data/ecfr-lists.json"),
  } as unknown as Env;
  const worker = makeWorker(makeLiveBackend());
  // Copy answers carry the copy's data version and are kept at the edge at most an hour.
  serveOrigin("ecfr.1102tools.com", (request, ctx) => worker.fetch(request, env, ctx), {copy, edgeTtl: 3600});
}
