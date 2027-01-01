// What the tool-call log says about how a Grants.gov call went, beyond the result
// every hosted server logs: which filters it used, by name; which kinds of note the
// answer carried; about how many opportunities matched; and whether get_grant gave an
// attachment's text. Only words from the fixed
// lists here and in notes.ts can come out: never a value someone sent, never anything
// from an answer. The privacy notice (public-docs.ts) says what is kept.
//
// It is one string, e.g. "size=1-9;filters=agency,keywords;notes=default_statuses",
// carried to the log line's `scope` by the header the shared logger already reads.
import {TOOLS} from "./tools.ts";
import {noteCode} from "./notes.ts";
import {isObject} from "./rpc.ts";

export const SCOPE_HEADER = "X-1102tools-Scope";

/** Settings that shape the answer rather than narrow it. */
const NOT_FILTERS = ["group_by", "limit", "max_passages", "offset", "sort", "top"];
/** The filters of each tool that has them, in alphabetical order. */
export const FILTERS: Record<string, string[]> = Object.fromEntries(TOOLS.filter(tool => /^(?:search|summarize)_/.test(tool.name))
  .map(tool => [tool.name, Object.keys(tool.inputSchema.properties).filter(name => !NOT_FILTERS.includes(name)).sort()]));

export const SIZES = ["0", "1-9", "10-99", "100+"] as const;
const sizeOf = (n: number): typeof SIZES[number] => n < 1 ? "0" : n < 10 ? "1-9" : n < 100 ? "10-99" : "100+";

function parsed(text: string): Record<string, any> | null {
  try {
    const value: unknown = JSON.parse(text);
    return isObject(value) ? value : null;
  } catch {
    return null;
  }
}

/** The filters a call sent something for, or null when its tool has none. The names are ours, not the caller's. */
function filtersIn(call: Record<string, any>): string[] | null {
  const name = call.params?.name;
  if (typeof name !== "string" || !Object.hasOwn(FILTERS, name)) return null;
  const args = isObject(call.params.arguments) ? call.params.arguments : {};
  return FILTERS[name].filter(filter => Object.hasOwn(args, filter) && args[filter] !== null && !(typeof args[filter] === "string" && !args[filter].trim()));
}

/** Every note in an answer: its own, its opportunities', the contact's, and the data status's warning and attachments note. */
function notesIn(data: Record<string, any>): string[] {
  const list = (value: unknown): unknown[] => (Array.isArray(value) ? value : []);
  return [data.warning, data.contact?.note, data.attachments?.note, ...list(data.notes), ...list(data.results).flatMap(result => list((result as any)?.notes))]
    .filter(text => typeof text === "string");
}

/** The code of a refusal that says attachments cannot be read, which is worded as the note is; no other refusal has one. */
function unavailable(result: Record<string, any>): string[] {
  const text = Array.isArray(result.content) ? (result.content[0] as {text?: unknown} | undefined)?.text : null;
  const code = typeof text === "string" ? noteCode(text.replace(/^Error executing tool [a-z_]+: /, "")) : "";
  return ["attachments_not_loaded", "attachments_unavailable", "attachments_updating", "attachment_search_unavailable"].filter(known => known === code);
}

/** Whether get_grant gave an attachment's text: "read" from its start, "more" from further in. */
export const ATTACHMENT_READS = ["read", "more"] as const;

/** Taken from the answer, not the settings sent: a refused read, a file with no text, an offset past the end
 * and a number that several records share all name an attachment and give none of its text, so none counts as a read. */
function attachmentRead(call: Record<string, any>, data: Record<string, any> | null): typeof ATTACHMENT_READS[number] | null {
  const given = call.params?.name === "get_grant" ? data?.attachment_text : null;
  if (!isObject(given) || typeof given.text !== "string" || !given.text) return null;
  return typeof given.offset === "number" && given.offset > 0 ? "more" : "read";
}

/** The label for one tools/call and its answer, or null for any other message. */
export function outcome(request: string, answer: string): string | null {
  const call = parsed(request);
  if (call?.method !== "tools/call") return null;
  const parts: string[] = [];
  const result = parsed(answer)?.result;
  const data = isObject(result) && result.isError !== true && isObject(result.structuredContent) ? result.structuredContent : null;
  if (typeof data?.total_matches === "number") parts.push(`size=${sizeOf(data.total_matches)}`);
  const filters = filtersIn(call);
  if (filters) parts.push(`filters=${filters.join(",") || "none"}`);
  const notes = data ? [...new Set(notesIn(data).map(noteCode))].sort() : isObject(result) && result.isError === true ? unavailable(result) : [];
  if (notes.length) parts.push(`notes=${notes.join(",")}`);
  const read = attachmentRead(call, data);
  if (read) parts.push(`attachment=${read}`);
  return parts.join(";") || null;
}

/** Adds the label to each tool call's answer. Outside the caches, so an answer kept there is labeled for the call at hand. */
export function withOutcome<E>(serve: (request: Request, env: E, ctx?: ExecutionContext) => Promise<Response>) {
  return async (request: Request, env: E, ctx?: ExecutionContext): Promise<Response> => {
    if (request.method !== "POST" || new URL(request.url).pathname !== "/mcp") return serve(request, env, ctx);
    const body = await request.arrayBuffer();
    const asked = new TextDecoder().decode(body);
    const response = await serve(new Request(request, {body}), env, ctx);
    // The origin server's own header, if it ever sends one, is not this label.
    if (parsed(asked)?.method !== "tools/call" || response.status !== 200 || !response.body) return response;
    const text = await response.text();
    const headers = new Headers(response.headers);
    headers.delete("Content-Length");
    headers.delete(SCOPE_HEADER);
    const label = outcome(asked, text);
    if (label) headers.set(SCOPE_HEADER, label);
    return new Response(text, {status: response.status, headers});
  };
}
