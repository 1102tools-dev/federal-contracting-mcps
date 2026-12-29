import {withToolCallLog} from "../../shared/edge.ts";
import {originFront, passThroughEnv} from "../../shared/origin-front.ts";
export {RateCounter} from "../../shared/rate-counter.ts";
import {TOOLS} from "./tools.ts";
import worker, {ADMISSION, PER_MINUTE, SHARED_ADDRESS_PER_MINUTE, type Env} from "./worker.ts";

// Production (ORIGIN_URL set): every call is answered by the origin server,
// which runs this same code over the database (src/origin.ts). There is no
// other database and no read of Grants.gov itself: when the origin server is
// down, tool calls answer "temporarily unavailable" and /health says so (503).
const front = originFront<Env>(
  {service: "grants-gov", label: "Grants.gov", perMinute: PER_MINUTE, platformPerMinute: SHARED_ADDRESS_PER_MINUTE, defaultTtl: 3600,
    tools: TOOLS.length, admission: ADMISSION, backup: false},
  worker.fetch,
  env => passThroughEnv(env),
);

export default {fetch: withToolCallLog("grants-gov", front)} satisfies ExportedHandler<Env>;
