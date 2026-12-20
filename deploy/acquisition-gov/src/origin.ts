// The Acquisition.gov server on the origin server (deploy/origin/compose.yaml,
// service acquisition-gov): the Worker's own code (src/worker.ts) over a local SQLite
// copy loaded by scripts/load_acquisition_gov.py with the D1 schema
// (schema.sql). The Worker sends every call here; there is no Cloudflare copy
// (with this server down, the Worker answers from its link index and reads
// acquisition.gov live for page text: src/link-index.ts, src/live.ts).
// GET /link-index serves that index, built from the copy's current snapshot;
// the gateway passes it only with the origin's secret, and only the Worker's
// cron trigger asks for it.
//
//   COPY_DB=/data/acquisition-gov.sqlite RELEASE_SHA=<sha> node src/origin.ts
import {ADMIT_ALL, SqliteCopy, releaseSha, serveOrigin, sqliteD1} from "../../shared/origin-node.ts";
import {buildLinkIndex} from "./link-index.ts";
import worker, {type Env} from "./worker.ts";

/** The origin server's handler: /link-index here, everything else as the Worker answers it. */
export function originHandler(env: Env) {
  let built: {snapshot: number; body: string} | undefined;
  return async (request: Request, ctx?: ExecutionContext): Promise<Response> => {
    if (new URL(request.url).pathname !== "/link-index") return worker.fetch(request, env, ctx);
    if (request.method !== "GET") return new Response(null, {status: 405, headers: {Allow: "GET"}});
    const index = await buildLinkIndexOnce();
    if (index === null) return new Response('{"status":"error","detail":"no current snapshot"}', {status: 503, headers: {"Content-Type": "application/json"}});
    return new Response(index, {headers: {"Content-Type": "application/json", "Cache-Control": "no-store"}});
  };

  // Built once per snapshot.
  async function buildLinkIndexOnce(): Promise<string | null> {
    const {results} = await env.DB.prepare("SELECT CAST(value AS INTEGER) AS id FROM meta WHERE key = 'current'").all();
    const snapshot = (results[0] as {id?: number} | undefined)?.id;
    if (snapshot === undefined || snapshot === null) return null;
    if (built?.snapshot === snapshot) return built.body;
    const index = await buildLinkIndex(env.DB);
    if (index === null) return null;
    built = {snapshot: index.snapshot, body: JSON.stringify(index)};
    return built.body;
  }
}

if (import.meta.main) {
  const copy = new SqliteCopy(process.env.COPY_DB ?? "/data/acquisition-gov.sqlite");
  const env = {DB: sqliteD1(() => copy.get()), REQUEST_LIMITER: ADMIT_ALL, RELEASE_SHA: releaseSha()} as unknown as Env;
  const handler = originHandler(env);
  // Answers carry the copy's data version and are kept at the edge at most an hour.
  serveOrigin("acquisition-gov.1102tools.com", (request, ctx) => handler(request, ctx), {copy, edgeTtl: 3600});
}
