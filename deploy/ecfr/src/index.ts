import {withToolCallLog} from "../../shared/edge.ts";
export {RateCounter} from "../../shared/rate-counter.ts";
import {makeLiveBackend} from "./live.ts";
import {makeWorker, type Env} from "./worker.ts";

// Production (ORIGIN_URL set): every MCP call goes to the origin server first,
// which runs this same code over a local SQLite copy (src/origin.ts). When it is
// down, this Worker is a pure pass-through: the protocol here and every tool
// call straight to https://www.ecfr.gov/api/... (src/live.ts), never the copy.
// The Worker has no copy of its own; tests give it one through env.DB.

export default {fetch: withToolCallLog("ecfr", makeWorker(makeLiveBackend()).fetch)} satisfies ExportedHandler<Env>;
