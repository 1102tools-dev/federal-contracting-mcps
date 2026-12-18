import {withToolCallLog} from "../../shared/edge.ts";
export {RateCounter} from "../../shared/rate-counter.ts";
import {serve, type WorkerEnv} from "./mcp.ts";

// Production has no D1 binding: the origin server answers from its own copy
// and, when it is down, the Worker passes every lookup to the GSA API
// (src/mcp.ts), so DB is never read here.
export default {
  fetch: withToolCallLog("gsa-perdiem", (request: Request, env: Env, ctx?: ExecutionContext) =>
    serve(request, env as unknown as WorkerEnv, {}, ctx)),
} satisfies ExportedHandler<Env>;
