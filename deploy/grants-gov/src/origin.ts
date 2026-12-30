// The Grants.gov server on the origin server (deploy/origin/compose.yaml,
// service grants-gov): the Worker's own code (src/worker.ts) over the SQLite
// file scripts/load_grants_gov.py builds once a day from Grants.gov's public
// file (schema.sql), and over the attachments file beside it, which may not be there yet
// (src/attachments.ts). The Worker sends every call here.
//
//   COPY_DB=/data/grants-gov.sqlite [ATTACHMENTS_DB=/data/grants-gov-attachments.sqlite] RELEASE_SHA=<sha> node src/origin.ts
import {dirname, join} from "node:path";
import type {DatabaseSync} from "node:sqlite";
import {ADMIT_ALL, SqliteCopy, releaseSha, serveOrigin, sqliteD1} from "../../shared/origin-node.ts";
import worker, {type Env} from "./worker.ts";

/** The data version of the answers: when the load in the open database finished (meta
 * loaded_at, an ISO time, which sorts as text). The daily file is swapped in whole and the open
 * connection reads the old one for up to a minute more; the new file's own time would mark
 * those answers as the new load's, and the edge would keep them as such for up to an hour.
 * With `key`, another time in the meta table (the attachments file's last_run_at). */
export function loadVersion(copy: {get(): DatabaseSync}, key = "loaded_at"): {version(): string | null} {
  let seen: {db: DatabaseSync; version: string | null} | undefined;
  return {
    version() {
      try {
        const db = copy.get();
        if (seen?.db !== db) {
          const row = db.prepare("SELECT value FROM meta WHERE key = ?").get(key) as {value?: unknown} | undefined;
          seen = {db, version: typeof row?.value === "string" && row.value ? row.value : null};
        }
        return seen.version;
      } catch {
        return null;
      }
    },
  };
}

/** Both files' versions as one: "<loaded_at>/<last_run_at>", which still sorts by time, or the main file's alone before
 * there are attachments. A new attachments file retires the answers kept from the one before, as a new load does. */
export function bothVersions(main: {version(): string | null}, attachments: {version(): string | null}): {version(): string | null} {
  return {version() {
    const [loaded, read] = [main.version(), attachments.version()];
    return loaded !== null && read !== null ? `${loaded}/${read}` : loaded;
  }};
}

if (import.meta.main) {
  const path = process.env.COPY_DB ?? "/data/grants-gov.sqlite";
  const copy = new SqliteCopy(path);
  const attachments = new SqliteCopy(process.env.ATTACHMENTS_DB ?? join(dirname(path), "grants-gov-attachments.sqlite"));
  const env = {DB: sqliteD1(() => copy.get()), ATTACHMENTS_DB: sqliteD1(() => attachments.get()), REQUEST_LIMITER: ADMIT_ALL, RELEASE_SHA: releaseSha()} as unknown as Env;
  // Answers carry their load's data version and are kept at the edge at most an hour.
  serveOrigin("grants-gov.1102tools.com", (request, ctx) => worker.fetch(request, env, ctx), {copy: bothVersions(loadVersion(copy), loadVersion(attachments, "last_run_at")), edgeTtl: 3600});
}
