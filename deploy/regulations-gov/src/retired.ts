// Retired hosted entry point, deployed by wrangler.retired.jsonc.
// The live server's code (src/index.ts, wrangler.jsonc) is kept for a rollback.
import {RetiredObject, retiredWorker} from "../../shared/retired.ts";

export default retiredWorker({
  slug: "regulations-gov",
  name: "Regulations.gov",
  packageDir: "regulations-gov-mcp",
  openaiChallenge: "x3_uGEyAvsCvt2FxJbs58OauWTCIf0lQij9L40XHXJk",
});

// Inert until the deleted_classes migration in the Cloudflare cleanup removes them.
export class RateCounter extends RetiredObject {}
export class RegulationsGov extends RetiredObject {}
