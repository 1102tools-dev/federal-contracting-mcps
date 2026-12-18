import {withToolCallLog} from "../../shared/edge.ts";
import {originFront, passThroughEnv} from "../../shared/origin-front.ts";
export {RateCounter} from "../../shared/rate-counter.ts";
import {TOOLS} from "./tools.ts";
import worker, {type Env} from "./worker.ts";

// Production (ORIGIN_URL set): every call is answered by the origin server,
// which runs this same code over its own copy (src/origin.ts). There is no
// Cloudflare copy: when the origin server is down, tool calls answer
// "Acquisition.gov data is temporarily unavailable". Without ORIGIN_URL (tests,
// wrangler dev) it answers from the DB binding (src/worker.ts).
const front = originFront<Env>(
  {service: "acquisition-gov", label: "Acquisition.gov", perMinute: 120, defaultTtl: 3600, tools: TOOLS.length,
    admission: {processing: 16, waiting: 200, total: 216, deadline_seconds: 55}, backup: false},
  worker.fetch,
  env => passThroughEnv(env),
);

export default {fetch: withToolCallLog("acquisition-gov", front)} satisfies ExportedHandler<Env>;
