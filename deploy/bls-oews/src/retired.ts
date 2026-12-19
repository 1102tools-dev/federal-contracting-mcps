// Retired hosted entry point, deployed by wrangler.retired.jsonc.
// The live server's code (src/index.ts, wrangler.jsonc) is kept for a rollback.
import {RetiredObject, retiredWorker} from "../../shared/retired.ts";

export default retiredWorker({
  slug: "bls-oews",
  name: "BLS OEWS",
  packageDir: "bls-oews-mcp",
  openaiChallenge: "q11no2K9CEbKKgRVFiX1-bq85Db_UsOZ9CgLFETi8hU",
});

// Inert until the deleted_classes migration in the Cloudflare cleanup removes them.
export class RateCounter extends RetiredObject {}
