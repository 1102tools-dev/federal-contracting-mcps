// Retired hosted entry point, deployed by wrangler.retired.jsonc.
// The live server's code (src/index.ts, wrangler.jsonc) is kept for a rollback.
import {RetiredObject, retiredWorker} from "../../shared/retired.ts";

export default retiredWorker({
  slug: "gsa-calc",
  name: "GSA CALC+",
  packageDir: "gsa-calc-mcp",
  openaiChallenge: "etopo1cQwHOzm4CKQlf45N6iSiHln6NC3gNiLIbcB-w",
});

// Inert until the deleted_classes migration in the Cloudflare cleanup removes them.
export class RateCounter extends RetiredObject {}
export class GSACalc extends RetiredObject {}
