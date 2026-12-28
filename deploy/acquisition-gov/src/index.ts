import {withToolCallLog} from "../../shared/edge.ts";
import {originFront, passThroughEnv} from "../../shared/origin-front.ts";
export {RateCounter} from "../../shared/rate-counter.ts";
import {readLinkIndex, refreshLinkIndex} from "./link-index.ts";
export {LinkIndexStore} from "./link-index.ts";
import {liveDatabase} from "./live.ts";
import {TOOLS} from "./tools.ts";
import worker, {PER_MINUTE, SHARED_ADDRESS_PER_MINUTE, type Env} from "./worker.ts";

// Production (ORIGIN_URL set): every call is answered by the origin server,
// which runs this same code over its own copy (src/origin.ts). There is no
// Cloudflare copy: when the origin server is down, this Worker is a
// pass-through, answering the same tools from the link index (titles, numbers
// and links the origin server sends every six hours: src/link-index.ts) and
// reading acquisition.gov live only for a page's text (src/live.ts), and
// /health says so (mode "pass_through"). Without ORIGIN_URL (tests, wrangler
// dev) it answers from the DB binding (src/worker.ts).
const front = originFront<Env>(
  {service: "acquisition-gov", label: "Acquisition.gov", perMinute: PER_MINUTE, platformPerMinute: SHARED_ADDRESS_PER_MINUTE, defaultTtl: 3600, tools: TOOLS.length,
    admission: {processing: 16, waiting: 200, total: 216, deadline_seconds: 55},
    // Pass-through reads of acquisition.gov, for all users together (FAILOVER_PER_MINUTE / FAILOVER_BURST vars).
    failover: {site: "acquisition.gov", perMinute: 30, burst: 5}},
  worker.fetch,
  (env, upstreamFetch) => passThroughEnv(env, {DB: liveDatabase({...(upstreamFetch ? {fetch: upstreamFetch} : {}), savedIndex: () => readLinkIndex(env)})}),
);

export default {
  fetch: withToolCallLog("acquisition-gov", front),
  // The cron trigger (wrangler.jsonc): keep the link index current from the origin server.
  async scheduled(_controller: unknown, env: Env, ctx: ExecutionContext) {
    ctx.waitUntil(refreshLinkIndex(env));
  },
} satisfies ExportedHandler<Env>;
