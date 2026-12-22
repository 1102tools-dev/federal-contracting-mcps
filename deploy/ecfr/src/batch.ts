// lookup_far_clause with section_ids: up to 10 clauses in one call (hosted only;
// tools-hosted.json). Each clause runs through the single-clause lookup with the
// other arguments unchanged, a few at a time; a clause that fails reports its own
// error and the rest still answer. The same pattern as deploy/sam-gov/src/batch.ts.
import {ToolError} from "./args.ts";
import type {Py} from "./pyjson.ts";

type Args = Record<string, unknown>;
type Obj = Record<string, any>;

/** Most clauses one call may look up. */
export const MAX_CLAUSES = 10;
/** Clauses looked up at the same time, so a 10-clause call doesn't send 10 requests together. */
const CONCURRENCY = 5;
/** Fields that describe the answer as a whole, not one clause: stated once at the top when every clause has the same value. */
const SHARED_FIELDS = ["date", "title", "note"];

const given = (value: unknown) => value !== undefined && value !== null;

/** The clauses a call asked for under section_ids (validated, deduplicated, in order),
 * or null when the call asks for one clause under section_id. */
export function clauseList(validated: Args, raw: Args): unknown[] | null {
  if (!given(validated.section_ids)) {
    if (!Object.hasOwn(raw, "section_id")) {
      throw new ToolError("'section_id' is required. Pass section_id for one clause, like '52.212-4', or section_ids for up to "
        + `${MAX_CLAUSES} clauses in one call.`);
    }
    return null;
  }
  if (given(validated.section_id)) throw new ToolError("Use section_id for one clause or section_ids for several, not both.");
  const seen = new Set<string>(), values: unknown[] = [];
  for (const value of validated.section_ids as unknown[]) {
    const key = String(value).trim().toUpperCase();
    if (!key || seen.has(key)) continue;
    seen.add(key);
    values.push(typeof value === "string" ? value.trim() : value);
  }
  if (!values.length) throw new ToolError("section_ids cannot be empty. Pass clause numbers like ['52.212-4', '52.204-21'].");
  if (values.length > MAX_CLAUSES) {
    throw new ToolError(`section_ids takes at most ${MAX_CLAUSES} clauses per call; got ${values.length}. Split the list across calls.`);
  }
  return values;
}

/** One answer for several clauses: `lookup` runs once per clause with section_id set to it. A ToolError
 * fills that clause's slot (`notFound` says whether it means the clause doesn't exist); anything else throws. */
export async function lookupClauses(raw: Args, values: unknown[], lookup: (args: Args) => Promise<Py>,
  notFound: (error: ToolError) => boolean): Promise<Py> {
  const rest: Args = {...raw};
  delete rest.section_ids;
  type Slot = {ok: true, result: Obj} | {ok: false, error: string, missing: boolean};
  const slots: Slot[] = new Array(values.length);
  let next = 0;
  const worker = async () => {
    while (next < values.length) {
      const i = next++;
      try {
        slots[i] = {ok: true, result: await lookup({...rest, section_id: values[i]}) as Obj};
      } catch (error) {
        if (!(error instanceof ToolError)) throw error;
        slots[i] = {ok: false, error: error.message, missing: notFound(error)};
      }
    }
  };
  await Promise.all(Array.from({length: Math.min(CONCURRENCY, values.length)}, worker));

  const results = slots.flatMap(s => (s.ok ? [s.result] : []));
  const shared: Obj = {};
  for (const field of SHARED_FIELDS) {
    const present = results.filter(r => field in r);
    if (present.length && present.length === results.length
      && present.every(r => JSON.stringify(r[field]) === JSON.stringify(present[0][field]))) shared[field] = present[0][field];
  }
  const lookups = values.map((value, i) => {
    const slot = slots[i];
    if (!slot.ok) return {section_id: value, error: slot.error};
    const own: Obj = {section_id: value};
    for (const [k, v] of Object.entries(slot.result)) if (!(k in shared)) own[k] = v;
    return own;
  });
  const missing = slots.filter(s => !s.ok && s.missing).length;
  const failed = slots.filter(s => !s.ok && !s.missing).length;
  const n = values.length;
  return {
    summary: `Looked up ${n} clause${n === 1 ? "" : "s"}: ${results.length} found, ${missing} not found`
      + `${failed ? `, ${failed} could not be looked up (see error)` : ""}. Each clause is listed under lookups in the order asked.`,
    lookupCount: n,
    ...(missing + failed ? {failedLookups: missing + failed} : {}),
    lookups,
    ...shared,
  } as Py;
}
