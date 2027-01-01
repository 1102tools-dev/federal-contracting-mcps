import {ORIGIN_BREAKER_MS, ORIGIN_RELEASE_HEADER, withToolCallLog, type EdgeAnswerCache} from "../../shared/edge.ts";
import {originFront, passThroughEnv, viaOrigin} from "../../shared/origin-front.ts";
export {RateCounter} from "../../shared/rate-counter.ts";
import {DataMissing} from "./args.ts";
import {attachmentHealth} from "./attachments.ts";
import {withOutcome} from "./outcomes.ts";
import {failureReason, readData} from "./rpc.ts";
import {TOOLS, type Database} from "./tools.ts";
import worker, {ADMISSION, PER_MINUTE, SHARED_ADDRESS_PER_MINUTE, type Env} from "./worker.ts";

// Production (ORIGIN_URL set): every call is answered by the origin server,
// which runs this same code over its own database (src/origin.ts). While it
// cannot answer (down, unreachable, unhealthy or on another release), this
// Worker answers from D1, which scripts/load_grants_gov.py keeps matching that
// database; the text of attachments then comes from R2, and they are searched
// in a D1 copy of their own (attachments.ts), which their job keeps matching. A circuit breaker (edge.ts originFirst) tries the origin server
// again after 30 seconds, so the way back needs nobody; it is one Worker
// instance's own, so the outage is also noted for the others (originDown).
// The caller's limits are counted before either is asked, and a call that comes
// to read D1, attachment searches included, also counts toward a lower one (worker.ts FAILOVER_PER_MINUTE).
// Grants.gov itself is never read.

/** How long /health waits for D1. */
const BACKUP_CHECK_MS = 3000;

/** Holds, for every Worker instance in this location, until when the origin server is left alone. */
const DOWN_NOTE = "https://origin-state.grants-gov.1102tools.com/down";
/** The same for this instance, so an outage it was told of is not noted again and the note runs out on time. */
const downUntil = new Map<string, number>();
const notes = () => (globalThis as {caches?: {default?: EdgeAnswerCache}}).caches?.default;

/** Whether an instance here found the origin server down in the last 30 seconds. */
async function originDown(env: Env): Promise<boolean> {
  const note = await notes()?.match(new Request(DOWN_NOTE)).catch(() => undefined);
  const until = note ? Number(await note.text()) : 0;
  if (!(until > Date.now())) return false;
  downUntil.set(env.ORIGIN_URL!, until);
  return true;
}

async function noteDown(env: Env): Promise<void> {
  if ((downUntil.get(env.ORIGIN_URL!) ?? 0) > Date.now()) return;
  const until = Date.now() + ORIGIN_BREAKER_MS;
  downUntil.set(env.ORIGIN_URL!, until);
  await notes()?.put(new Request(DOWN_NOTE), new Response(String(until), {headers: {"Cache-Control": `public, max-age=${ORIGIN_BREAKER_MS / 1000}`}})).catch(() => {});
}

const front = originFront<Env>(
  {service: "grants-gov", label: "Grants.gov", perMinute: PER_MINUTE, platformPerMinute: SHARED_ADDRESS_PER_MINUTE, defaultTtl: 3600,
    tools: TOOLS.length, admission: ADMISSION},
  worker.fetch,
  // Limits are already counted by the front; the database stays, with the lower limits on reading it.
  env => env.DB ? passThroughEnv(env, {DB: env.DB, PASS_THROUGH: false, FAILOVER_LIMITS: {AI_LIMITER: env.AI_LIMITER, RATE_COUNTER: env.RATE_COUNTER}}) : passThroughEnv(env),
);

type Backup = {status: "ok"; file_date: string} | {status: "not_loaded"} | {status: "unavailable"; reason: string};

/** Whether D1 could answer now, and the date of the file it holds. */
async function backupState(env: Env): Promise<Backup> {
  let timer: ReturnType<typeof setTimeout> | undefined;
  try {
    const late = new Promise<never>((_, reject) => { timer = setTimeout(() => reject(new Error("D1 check timed out")), BACKUP_CHECK_MS); });
    const fileDate = async (db: Database): Promise<string> => {
      const {results} = await db.prepare("SELECT key, value FROM meta WHERE key IN ('current', 'file_date')").all();
      const meta = Object.fromEntries(results.map(row => [row.key, row.value]));
      if (meta.current !== "1" || !meta.file_date) throw new DataMissing();
      return meta.file_date;
    };
    return {status: "ok", file_date: await Promise.race([readData(env.DB, fileDate), late])};
  } catch (error) {
    if (error instanceof DataMissing) return {status: "not_loaded"};
    // No binding, D1 not answering, or its tables not made yet.
    const reason = failureReason(error);
    console.log(JSON.stringify({event: "backup_check_failed", reason}));
    return {status: "unavailable", reason};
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
  const attachments = await attachmentHealth(env, up ? backup.file_date : null);
  return new Response(JSON.stringify({...body, status: up ? "ok" : "error", mode: up ? "d1_backup" : "down", attachments, backup}), {status: up ? 200 : 503, headers});
}

async function serve(request: Request, env: Env, ctx?: ExecutionContext): Promise<Response> {
  const path = new URL(request.url).pathname;
  if (!viaOrigin(env) || (path !== "/mcp" && path !== "/health")) return front(request, env, ctx);
  const known = Boolean(env.DB) && await originDown(env);
  // With no server in the address, the shared front goes straight to D1 (its log line then gives the reason not_configured).
  let response = await front(request, known ? {...env, ORIGIN_URL: "/"} : env, ctx);
  // The shared front's name for "answered by this Worker itself"; here that is D1. Named as SAM.gov names it.
  const backup = response.headers.get("X-1102tools-Backend") === "pass-through";
  if (backup) {
    response = new Response(response.body, response);
    response.headers.set("X-1102tools-Backend", "backup");
  }
  let mismatch = response.headers.get(ORIGIN_RELEASE_HEADER) === "mismatch";
  if (path === "/health" && backup) {
    const body = await response.json() as {origin?: {reason?: string}};
    if (known) body.origin = {reason: "circuit_open"};
    mismatch = body.origin?.reason === "release_mismatch";
    response = new Response(JSON.stringify(body), response);
  }
  // Another release is no outage: the front keeps checking for it.
  if (backup && !known && !mismatch && env.DB) await noteDown(env);
  return path === "/health" ? health(response, env) : response;
}

export default {fetch: withToolCallLog("grants-gov", withOutcome(serve))} satisfies ExportedHandler<Env>;
