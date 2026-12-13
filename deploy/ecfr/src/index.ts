import {Container, getContainer} from "@cloudflare/containers";
import {explainCapacity, explainUnavailable, fetchWithRetry, originFirst, withToolCallLog} from "../../shared/edge.ts";
export {RateCounter} from "../../shared/rate-counter.ts";
import {makeWorker, type Env} from "./worker.ts";

// The protocol and most tool calls are answered by the Worker from D1
// (src/worker.ts); the rest go to the Python server below (Origin first,
// then container fallback), wrapped in edge L1 cache by src/worker.ts.

export class ECFR extends Container<Env> {
  defaultPort = 8080;
  sleepAfter = "2m";
}

/** A request the copy can't answer, sent as received: the Origin first, then the container. */
async function toBackend(request: Request, body: ArrayBuffer | null, env: Env): Promise<Response> {
  const url = new URL(request.url);
  try {
    const headers = new Headers(request.headers);
    headers.set("Host", "container.internal");
    headers.delete("Origin");
    headers.delete("Cookie");
    headers.delete("Authorization");
    headers.delete("Content-Length");
    const forwarded = () => new Request(`http://container.internal${url.pathname}`, {
      method: request.method, headers, body,
    });
    // A single named instance preserves process/file pacing across all users.
    const container = getContainer(env.BACKEND as DurableObjectNamespace<ECFR>, "public-ecfr");
    // Origin L2 (deploy/origin) -> container fallback (L1 cache is handled in src/worker.ts).
    const response = await originFirst(
      env,
      url.pathname,
      {method: request.method, headers, body},
      () => fetchWithRetry(() => container.fetch(forwarded())),
    );
    const backend = response.headers.get("X-1102tools-Backend");
    const explained = explainCapacity(response, body, "eCFR");
    if (backend && explained !== response) explained.headers.set("X-1102tools-Backend", backend);
    return explained;
  } catch {
    console.log(JSON.stringify({event: "backend_unavailable", reason: "container_request_failed"}));
    return explainUnavailable(body, "eCFR");
  }
}

export default {fetch: withToolCallLog("ecfr", makeWorker(toBackend).fetch)} satisfies ExportedHandler<Env>;
