// The Grants.gov server on the origin server (deploy/origin/compose.yaml,
// service grants-gov): the Worker's own code (src/worker.ts) over the SQLite
// file scripts/load_grants_gov.py builds once a day from Grants.gov's public
// file (schema.sql). The Worker sends every call here.
//
//   COPY_DB=/data/grants-gov.sqlite RELEASE_SHA=<sha> node src/origin.ts
import type {DatabaseSync} from "node:sqlite";
import {ADMIT_ALL, SqliteCopy, releaseSha, serveOrigin, sqliteD1} from "../../shared/origin-node.ts";
import worker, {type Env} from "./worker.ts";

/** The data version of the answers: when the load in the open database finished (meta
 * loaded_at, an ISO time, which sorts as text). The daily file is swapped in whole and the open
 * connection reads the old one for up to a minute more; the new file's own time would mark
 * those answers as the new load's, and the edge would keep them as such for up to an hour. */
export function loadVersion(copy: {get(): DatabaseSync}): {version(): string | null} {
  let seen: {db: DatabaseSync; version: string | null} | undefined;
  return {
    version() {
      try {
        const db = copy.get();
        if (seen?.db !== db) {
          const row = db.prepare("SELECT value FROM meta WHERE key = 'loaded_at'").get() as {value?: unknown} | undefined;
          seen = {db, version: typeof row?.value === "string" && row.value ? row.value : null};
        }
        return seen.version;
      } catch {
        return null;
      }
    },
  };
}

if (import.meta.main) {
  const copy = new SqliteCopy(process.env.COPY_DB ?? "/data/grants-gov.sqlite");
  const env = {DB: sqliteD1(() => copy.get()), REQUEST_LIMITER: ADMIT_ALL, RELEASE_SHA: releaseSha()} as unknown as Env;
  // Answers carry their load's data version and are kept at the edge at most an hour.
  serveOrigin("grants-gov.1102tools.com", (request, ctx) => worker.fetch(request, env, ctx), {copy: loadVersion(copy), edgeTtl: 3600});
}
