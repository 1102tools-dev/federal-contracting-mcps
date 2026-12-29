// The Grants.gov server on the origin server (deploy/origin/compose.yaml,
// service grants-gov): the Worker's own code (src/worker.ts) over the SQLite
// file scripts/load_grants_gov.py builds once a day from Grants.gov's public
// file (schema.sql). The Worker sends every call here.
//
//   COPY_DB=/data/grants-gov.sqlite RELEASE_SHA=<sha> node src/origin.ts
import {ADMIT_ALL, SqliteCopy, releaseSha, serveOrigin, sqliteD1} from "../../shared/origin-node.ts";
import worker, {type Env} from "./worker.ts";

if (import.meta.main) {
  const copy = new SqliteCopy(process.env.COPY_DB ?? "/data/grants-gov.sqlite");
  const env = {DB: sqliteD1(() => copy.get()), REQUEST_LIMITER: ADMIT_ALL, RELEASE_SHA: releaseSha()} as unknown as Env;
  // Answers carry the file's data version and are kept at the edge at most an hour.
  serveOrigin("grants-gov.1102tools.com", (request, ctx) => worker.fetch(request, env, ctx), {copy, edgeTtl: 3600});
}
