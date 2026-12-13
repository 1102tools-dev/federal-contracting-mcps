import {withToolCallLog} from "../../shared/edge.ts";
export {RateCounter} from "../../shared/rate-counter.ts";
import {serve} from "./mcp.ts";

export default {
  fetch: withToolCallLog("gsa-perdiem", (request: Request, env: Env, ctx?: ExecutionContext) => serve(request, env, {}, ctx)),
} satisfies ExportedHandler<Env>;

