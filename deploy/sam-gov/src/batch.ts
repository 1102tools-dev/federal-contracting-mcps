import {ToolError} from "./public-types.ts";

type Args = Record<string, unknown>;
type Row = Record<string, any>;

/** Most UEIs (exact, one record each) and names (fuzzy, often several records each) one call may look up.
 *  Names stay at 10 so an answer for a whole list stays short enough for the AI to read every record. */
export const MAX_BATCH_UEIS = 50;
export const MAX_BATCH_NAMES = 10;
/** Notices carry full descriptions, so a bundle stays small and leaves attachment text out. */
export const MAX_BATCH_NOTICES = 10;
/** Lookups run at the same time, a few at once, so a 50-UEI call doesn't open 50 origin requests together. */
const CONCURRENCY = 5;
/** Fields that describe the data, not one lookup: when every lookup returns the same value, the batch answer
 *  states it once at the top instead of once per lookup. */
const SHARED_FIELDS = ["stale", "file_age_hours", "stale_after_hours", "source", "file_name", "file_date",
  "updates_through", "source_url", "data_as_of", "loaded_at", "incomplete"];

export type BatchSpec = {listKey: string, singleKey: string, max: number, what: string};

/** The list a call asked for under one of `specs`, or null when the call is a single lookup. */
export function batchRequest(args: Args, specs: BatchSpec[]): {spec: BatchSpec, values: string[]} | null {
  const asked = specs.filter(s => args[s.listKey] !== undefined && args[s.listKey] !== null);
  if (!asked.length) return null;
  if (asked.length > 1) throw new ToolError(`Use one list per call: ${asked.map(s => s.listKey).join(" or ")}.`);
  const spec = asked[0], raw = args[spec.listKey];
  if (args[spec.singleKey] !== undefined && args[spec.singleKey] !== null) throw new ToolError(`Use ${spec.singleKey} for one ${spec.what} or ${spec.listKey} for several, not both.`);
  if (!Array.isArray(raw)) throw new ToolError(`${spec.listKey} must be a list.`);
  if (raw.some(v => typeof v !== "string")) throw new ToolError(`${spec.listKey} must be a list of strings.`);
  const seen = new Set<string>(), values: string[] = [];
  for (const v of raw as string[]) {
    const key = v.trim().toUpperCase();
    if (!key || seen.has(key)) continue;
    seen.add(key); values.push(v.trim());
  }
  if (!values.length) throw new ToolError(`${spec.listKey} cannot be empty.`);
  if (values.length > spec.max) throw new ToolError(`${spec.listKey} takes at most ${spec.max} ${spec.what}s per call; got ${values.length}. Split the list across calls.`);
  return {spec, values};
}

/** Runs `run` once per value (the other arguments unchanged) and returns one answer: a lookup that fails
 *  reports its own error and the rest still answer. */
export async function runBatch(args: Args, request: {spec: BatchSpec, values: string[]}, run: (args: Args) => Promise<Row>,
  found: (result: Row) => boolean = r => Number(r.totalRecords ?? 0) > 0): Promise<Row> {
  const {spec, values} = request;
  const rest: Args = {...args};
  delete rest[spec.listKey];
  const answers: Row[] = new Array(values.length);
  let next = 0;
  const worker = async () => {
    while (next < values.length) {
      const i = next++;
      try {
        answers[i] = {ok: true, result: await run({...rest, [spec.singleKey]: values[i]})};
      } catch (error) {
        if (!(error instanceof ToolError)) throw error;
        answers[i] = {ok: false, error: error.message};
      }
    }
  };
  await Promise.all(Array.from({length: Math.min(CONCURRENCY, values.length)}, worker));

  const results = answers.filter(a => a.ok).map(a => a.result as Row);
  const shared: Row = {};
  for (const field of SHARED_FIELDS) {
    const present = results.filter(r => field in r);
    if (present.length && present.length === results.length && present.every(r => JSON.stringify(r[field]) === JSON.stringify(present[0][field]))) shared[field] = present[0][field];
  }
  const noteSets = results.map(r => Array.isArray(r.notes) ? r.notes as string[] : []);
  const commonNotes = noteSets.length ? noteSets[0].filter(n => noteSets.every(set => set.includes(n))) : [];
  const failed = answers.filter(a => !a.ok).length;
  const lookups = values.map((value, i) => {
    const a = answers[i];
    if (!a.ok) return {[spec.singleKey]: value, error: a.error};
    const own: Row = {[spec.singleKey]: value};
    for (const [k, v] of Object.entries(a.result as Row)) {
      if (k in shared) continue;
      if (k === "notes") {
        const extra = (v as string[]).filter(n => !commonNotes.includes(n));
        if (extra.length) own.notes = extra;
        continue;
      }
      own[k] = v;
    }
    return own;
  });
  const matched = results.filter(found).length;
  const incomplete = results.some(r => r.incomplete);
  return {
    summary: `Looked up ${values.length} ${spec.what}${values.length === 1 ? "" : "s"}: ${matched} with a match, ${results.length - matched} with none${failed ? `, ${failed} that could not be looked up (see error)` : ""}. Each lookup is listed in the order asked.`,
    lookupCount: values.length,
    ...(failed ? {failedLookups: failed} : {}),
    lookups,
    ...shared,
    ...(incomplete ? {incomplete: true} : {}),
    notes: commonNotes,
  };
}
