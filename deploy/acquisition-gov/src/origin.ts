// The Acquisition.gov server on the origin server (deploy/origin/compose.yaml,
// service acquisition-gov): the Worker's own code (src/worker.ts) over a local SQLite
// copy loaded by scripts/load_acquisition_gov.py with the D1 schema
// (schema.sql). The Worker sends every call here; there is no Cloudflare copy
// (with this server down, the Worker reads acquisition.gov live: src/live.ts).
//
//   COPY_DB=/data/acquisition-gov.sqlite RELEASE_SHA=<sha> node src/origin.ts
import {ADMIT_ALL, SqliteCopy, releaseSha, serveOrigin, sqliteD1} from "../../shared/origin-node.ts";
import worker, {type Env} from "./worker.ts";

if (import.meta.main) {
  const copy = new SqliteCopy(process.env.COPY_DB ?? "/data/acquisition-gov.sqlite");
  const env = {DB: sqliteD1(() => copy.get()), REQUEST_LIMITER: ADMIT_ALL, RELEASE_SHA: releaseSha()} as unknown as Env;
  // Answers carry the copy's data version and are kept at the edge at most an hour.
  serveOrigin("acquisition-gov.1102tools.com", (request, ctx) => worker.fetch(request, env, ctx), {copy, edgeTtl: 3600});
}
