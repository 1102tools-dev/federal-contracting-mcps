// The eCFR server on the origin server (deploy/origin/compose.yaml, service
// ecfr): the Worker's own code (src/worker.ts) over a local SQLite copy of the
// eCFR, built and kept fresh by scripts/load_ecfr.py with the same schema as D1
// (schema.sql). The copy answers current text; anything it can't answer goes
// from here straight to ecfr.gov (src/live.ts), whose answers are kept in a
// second memory cache for as long as liveCacheSeconds allows. The Worker sends every call
// here first and becomes a pure pass-through to ecfr.gov only when this server
// is down. Per-address limits are applied by the Worker, not here.
//
//   ECFR_COPY_DB=/data/ecfr.sqlite RELEASE_SHA=<sha> node src/origin.ts
import {ADMIT_ALL, MemoryCache, SqliteCopy, cacheBytes, releaseSha, serveOrigin, sqliteD1} from "../../shared/origin-node.ts";
import {configureLiveCache, makeLiveBackend} from "./live.ts";
import type {Env} from "./rpc.ts";
import {makeWorker} from "./worker.ts";

export {MemoryCache, sqliteD1};

if (import.meta.main) {
  const copy = new SqliteCopy(process.env.ECFR_COPY_DB ?? "/data/ecfr.sqlite");
  // Answers keyed by tool, arguments and copy version (src/rpc.ts), each kept a day at most.
  const answers = new MemoryCache(cacheBytes(128));
  // eCFR's own answers to live lookups (src/live.ts liveCacheSeconds).
  const live = new MemoryCache(Number(process.env.ECFR_LIVE_CACHE_MB ?? "64") * 1024 * 1024);
  configureLiveCache(fetch, live);
  const env = {
    DB: sqliteD1(() => copy.get()),
    REQUEST_LIMITER: ADMIT_ALL,
    RELEASE_SHA: releaseSha(),
    ANSWER_CACHE: answers,
  } as unknown as Env;
  const worker = makeWorker(makeLiveBackend());
  serveOrigin("ecfr.1102tools.com", (request, ctx) => worker.fetch(request, env, ctx), {caches: [answers, live]});
}
