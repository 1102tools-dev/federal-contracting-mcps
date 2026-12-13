import {withToolCallLog} from "../../shared/edge.ts";
export {RateCounter} from "../../shared/rate-counter.ts";
import {makeLiveBackend} from "./live.ts";
import {makeWorker, type Env} from "./worker.ts";

// The protocol and current-text tools are answered by the Worker from D1
// (src/worker.ts); live eCFR API tools and historical/raw_xml fallbacks call
// https://www.ecfr.gov/api/... directly (src/live.ts), wrapped in edge L1 cache.

export default {fetch: withToolCallLog("ecfr", makeWorker(makeLiveBackend()).fetch)} satisfies ExportedHandler<Env>;
