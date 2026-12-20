import {withToolCallLog} from "../../shared/edge.ts";
import {originFront, passThroughEnv} from "../../shared/origin-front.ts";
export {RateCounter} from "../../shared/rate-counter.ts";
import {liveDatabase} from "./live.ts";
import {TOOLS} from "./tools.ts";
import worker, {type Env} from "./worker.ts";

// Production (ORIGIN_URL set): every call is answered by the origin server,
// which runs this same code over its own copy (src/origin.ts). There is no
// Cloudflare copy: when the origin server is down, this Worker is a
// pass-through, answering the same tools by reading acquisition.gov live
// (src/live.ts), and /health says so (mode "pass_through"). Without
// ORIGIN_URL (tests, wrangler dev) it answers from the DB binding (src/worker.ts).
const front = originFront<Env>(
  {service: "acquisition-gov", label: "Acquisition.gov", perMinute: 120, defaultTtl: 3600, tools: TOOLS.length,
    admission: {processing: 16, waiting: 200, total: 216, deadline_seconds: 55},
    // Pass-through reads of acquisition.gov, for all users together (FAILOVER_PER_MINUTE / FAILOVER_BURST vars).
    failover: {site: "acquisition.gov", perMinute: 30, burst: 5}},
  worker.fetch,
  (env, upstreamFetch) => passThroughEnv(env, {DB: liveDatabase(upstreamFetch ? {fetch: upstreamFetch} : {})}),
);

export default {fetch: withToolCallLog("acquisition-gov", front)} satisfies ExportedHandler<Env>;
