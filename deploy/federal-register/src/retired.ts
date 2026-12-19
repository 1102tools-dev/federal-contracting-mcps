// Retired hosted entry point, deployed by wrangler.retired.jsonc.
// The live server's code (src/index.ts, wrangler.jsonc) is kept for a rollback.
import {RetiredObject, retiredWorker} from "../../shared/retired.ts";

export default retiredWorker({
  slug: "federal-register",
  name: "Federal Register",
  packageDir: "federal-register-mcp",
  downloads: {data: "Federal Register", url: "https://1102tools.com/federal-register-downloads"},
  openaiChallenge: "NaKJN7H8hUpKoAEoBSJUbQDa_w4WAYixUTR-l3KJw-c",
});

// Inert until the deleted_classes migration in the Cloudflare cleanup removes them.
export class RateCounter extends RetiredObject {}
export class FederalRegister extends RetiredObject {}
