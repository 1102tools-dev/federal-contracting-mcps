// The GSA Per Diem server on the origin server (deploy/origin/compose.yaml,
// service gsa-perdiem): the Worker's own code (src/mcp.ts) over a local SQLite
// copy of the bundled GSA files, loaded by scripts/load_gsa_perdiem.py with the
// D1 schema (schema.sql). City lookups and years not copied call the GSA Per
// Diem API with the key in PERDIEM_API_KEY. The Worker sends every call here
// first and is a pure pass-through to the GSA API only when this server is down.
//
//   COPY_DB=/data/gsa-perdiem.sqlite PERDIEM_API_KEY=... RELEASE_SHA=<sha> node src/origin.ts
import {ADMIT_ALL, MemoryCache, SqliteCopy, cacheBytes, releaseSha, serveOrigin, sqliteD1} from "../../shared/origin-node.ts";
import {serve, type WorkerEnv} from "./mcp.ts";

if (import.meta.main) {
  const copy = new SqliteCopy(process.env.COPY_DB ?? "/data/gsa-perdiem.sqlite");
  const env = {
    DB: sqliteD1(() => copy.get()),
    REQUEST_LIMITER: ADMIT_ALL,
    PERDIEM_API_KEY: process.env.PERDIEM_API_KEY,
    RELEASE_SHA: releaseSha(),
  } as unknown as WorkerEnv;
  // One process: the GSA API budget and spacing are kept in memory, not in the read-only copy.
  // GSA's answers, each kept as long as its Cache-Control allows (24 hours, src/upstream.ts).
  const cache = new MemoryCache(cacheBytes(64));
  serveOrigin("gsa-perdiem.1102tools.com", (request, ctx) =>
    serve(request, env, {cache: cache as any, upstream: {db: undefined}}, ctx), {caches: [cache]});
}
