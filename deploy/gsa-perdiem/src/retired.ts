// Retired hosted entry point, deployed by wrangler.retired.jsonc.
// The live server's code (src/index.ts, wrangler.jsonc) is kept for a rollback.
import {RetiredObject, retiredWorker} from "../../shared/retired.ts";

export default retiredWorker({
  slug: "gsa-perdiem",
  name: "GSA Per Diem",
  packageDir: "gsa-perdiem-mcp",
  downloads: {data: "GSA Per Diem rate", url: "https://1102tools.com/perdiem-downloads"},
  openaiChallenge: "4iEnNO5K7K3FqOnh9tyUtH6Sno66LC2A6eY_6Xkejz8",
});

// Inert until the deleted_classes migration in the Cloudflare cleanup removes them.
export class RateCounter extends RetiredObject {}
