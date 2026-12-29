import {withToolCallLog} from "../../shared/edge.ts";
import {originFront, passThroughEnv, viaOrigin} from "../../shared/origin-front.ts";
export {RateCounter} from "../../shared/rate-counter.ts";
import {TOOLS} from "./tools.ts";
import worker, {ADMISSION, PER_MINUTE, SHARED_ADDRESS_PER_MINUTE, type Env} from "./worker.ts";

// Production (ORIGIN_URL set): every call is answered by the origin server,
// which runs this same code over its own database (src/origin.ts). While it
// cannot answer (down, unreachable, unhealthy or on another release), this
// Worker answers from D1, which scripts/load_grants_gov.py keeps matching that
// database; a circuit breaker (edge.ts originFirst) tries the origin server
// again after 30 seconds, so the way back needs nobody. The caller's limits are
// counted before either is asked. Grants.gov itself is never read.

/** How long /health waits for D1. */
const BACKUP_CHECK_MS = 3000;

const front = originFront<Env>(
  {service: "grants-gov", label: "Grants.gov", perMinute: PER_MINUTE, platformPerMinute: SHARED_ADDRESS_PER_MINUTE, defaultTtl: 3600,
    tools: TOOLS.length, admission: ADMISSION},
  worker.fetch,
  // Limits are already counted by the front; the database stays.
  env => env.DB ? passThroughEnv(env, {DB: env.DB, PASS_THROUGH: false}) : passThroughEnv(env),
);

type Backup = {status: "ok"; file_date: string} | {status: "not_loaded" | "unavailable"};

/** Whether D1 could answer now, and the date of the file it holds. */
async function backupState(env: Env): Promise<Backup> {
  let timer: ReturnType<typeof setTimeout> | undefined;
  try {
    const late = new Promise<never>((_, reject) => { timer = setTimeout(() => reject(new Error("timeout")), BACKUP_CHECK_MS); });
    const {results} = await Promise.race([env.DB.prepare("SELECT key, value FROM meta WHERE key IN ('current', 'file_date')").all(), late]);
    const meta = Object.fromEntries(results.map(row => [row.key, row.value]));
    return meta.current === "1" && meta.file_date ? {status: "ok", file_date: meta.file_date} : {status: "not_loaded"};
  } catch {
    // No binding, D1 not answering, or its tables not made yet.
    return {status: "unavailable"};
  } finally {
    clearTimeout(timer);
  }
}

/** /health with the state of D1 added. With the origin server not answering it is 200 (mode d1_backup)
 * only when D1 can take its place. scripts/check_hosted_health.py reads all of it. */
async function health(response: Response, env: Env): Promise<Response> {
  const backend = response.headers.get("X-1102tools-Backend");
  if (backend !== "origin" && backend !== "backup") return response;
  const [body, backup] = await Promise.all([response.json() as Promise<Record<string, unknown>>, backupState(env)]);
  const headers = new Headers(response.headers);
  headers.delete("Content-Length");
  if (backend === "origin") return new Response(JSON.stringify({...body, backup}), {status: response.status, headers});
  const up = backup.status === "ok";
  return new Response(JSON.stringify({...body, status: up ? "ok" : "error", mode: up ? "d1_backup" : "down", backup}), {status: up ? 200 : 503, headers});
}

async function serve(request: Request, env: Env, ctx?: ExecutionContext): Promise<Response> {
  let response = await front(request, env, ctx);
  if (!viaOrigin(env)) return response;
  // The shared front's name for "answered by this Worker itself"; here that is D1. Named as SAM.gov names it.
  if (response.headers.get("X-1102tools-Backend") === "pass-through") {
    response = new Response(response.body, response);
    response.headers.set("X-1102tools-Backend", "backup");
  }
  return new URL(request.url).pathname === "/health" ? health(response, env) : response;
}

export default {fetch: withToolCallLog("grants-gov", serve)} satisfies ExportedHandler<Env>;
