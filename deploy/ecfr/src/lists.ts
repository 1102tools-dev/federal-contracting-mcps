// find_recent_changes and get_corrections from saved lists instead of
// ecfr.gov. On the origin server, `load_ecfr.py lists` saves per title every
// version eCFR lists as issued in the last year (its versioner, all pages, in
// eCFR's order) and eCFR's corrections answer, each with when it was fetched
// (src/origin.ts reads that file as env.LISTS). Here the live tool code in
// src/live.ts runs unchanged, with its eCFR requests answered from the saved
// lists the way eCFR answers them: versions filtered by issue_date[gte] and
// part and paged 1,000 at a time, corrections as fetched. So validation,
// filters, order, counts, notes and errors are the live code's own.
//
// A call is answered here only when every request it makes can be: the title
// is saved, the list is under LISTS_MAX_AGE_HOURS old, since_date is inside the
// saved window, and (for versions) the copy's latest_issue_date for the title
// still equals the one saved with the list, so a version eCFR issued after the
// list was saved sends the call to eCFR. Anything else (a chapter filter
// outside title 48, which needs eCFR's structure, or any other request) is
// passed to live.
import {callLiveTool, type FetchFn} from "./live.ts";
import {dumps, parseJson, type Py} from "./pyjson.ts";
import type {Database} from "./data.ts";

/** Tools answered from the saved lists when they can be (a subset of LIVE_TOOLS). */
export const LIST_TOOLS = new Set(["find_recent_changes", "get_corrections"]);
/** A saved list is used while it is younger than this (it is fetched again at least every 20 hours). */
export const LISTS_MAX_AGE_HOURS = 26;
const LISTS_FORMAT = 1;
// eCFR's version history comes 1,000 versions to a page.
const VERSION_PAGE = 1000;

type Obj = Record<string, any>;
export interface SavedLists {
  format: number;
  versions: Record<string, {fetched_at: string; since: string; latest_issue_date: unknown; content_versions: unknown[]}>;
  corrections: Record<string, {fetched_at: string; response: Py}>;
}

/** Why a call could not be answered here (reported as the Forward reason). */
class Miss extends Error {}

const ageHours = (stamp: unknown, now: number) => {
  const at = typeof stamp === "string" ? Date.parse(stamp) : NaN;
  return Number.isNaN(at) ? Infinity : (now - at) / 3_600_000;
};

function versionsPage(lists: SavedLists, number: string, params: URLSearchParams, now: number): string {
  const entry = Object.hasOwn(lists.versions, number) ? lists.versions[number] : undefined;
  if (!entry) throw new Miss("lists_missing");
  if (!(ageHours(entry.fetched_at, now) < LISTS_MAX_AGE_HOURS)) throw new Miss("lists_stale");
  const since = params.get("issue_date[gte]");
  if (since === null || typeof entry.since !== "string" || since < entry.since) throw new Miss("lists_window");
  const part = params.get("part");
  const page = Number(params.get("page") ?? "1");
  if (!Number.isInteger(page) || page < 1) throw new Miss("live_only");
  const matching = entry.content_versions.filter(raw => {
    const v = (raw ?? {}) as Obj;
    return String(v.issue_date ?? "") >= since && (part === null || (v.part !== null && v.part !== undefined && String(v.part) === part));
  });
  const pages = Math.max(1, Math.ceil(matching.length / VERSION_PAGE));
  return dumps({content_versions: matching.slice((page - 1) * VERSION_PAGE, page * VERSION_PAGE) as Py[], meta: {total_pages: pages}});
}

/** A FetchFn over the saved lists: the requests find_recent_changes and
 * get_corrections send, answered as eCFR would; anything else is a Miss. */
export function savedFetch(lists: SavedLists, now: number, served: Set<string>, missed: {reason: string | null}): FetchFn {
  return async (input) => {
    try {
      const url = new URL(typeof input === "string" ? input : input instanceof URL ? input.toString() : input.url);
      const keys = [...url.searchParams.keys()];
      const versions = /^\/api\/versioner\/v1\/versions\/title-(\d+)$/.exec(url.pathname);
      if (versions && keys.every(k => k === "issue_date[gte]" || k === "part" || k === "page") && new Set(keys).size === keys.length) {
        const text = versionsPage(lists, versions[1], url.searchParams, now);
        served.add(versions[1]);
        return new Response(text, {status: 200, headers: {"Content-Type": "application/json"}});
      }
      if (url.pathname === "/api/admin/v1/corrections.json" && keys.length === 1 && keys[0] === "title") {
        const number = url.searchParams.get("title")!;
        const entry = Object.hasOwn(lists.corrections, number) ? lists.corrections[number] : undefined;
        if (!entry) throw new Miss("lists_missing");
        if (!(ageHours(entry.fetched_at, now) < LISTS_MAX_AGE_HOURS)) throw new Miss("lists_stale");
        return new Response(dumps(entry.response), {status: 200, headers: {"Content-Type": "application/json"}});
      }
      throw new Miss("live_only");
    } catch (error) {
      missed.reason ??= error instanceof Miss ? error.message : "lists_unreadable";
      throw error;
    }
  };
}

/** The copy's latest_issue_date for a title (titles.json as the copy last read it). */
async function copyLatestIssue(db: Database, title: number): Promise<unknown> {
  const {results} = await db.prepare("SELECT json FROM titles WHERE number = ?1").bind(title).all<{json: string}>();
  if (!results[0]) return undefined;
  const entry = parseJson(results[0].json) as Obj | null;
  return entry && typeof entry === "object" ? entry.latest_issue_date : undefined;
}

/** A tools/call result from the saved lists, or why the call must go to eCFR live. */
export async function answerFromLists(
  name: string, args: Record<string, unknown>, env: {LISTS?: () => SavedLists | null; DB: Database}, now = Date.now(),
): Promise<{result: Record<string, Py>} | {reason: string}> {
  let lists: SavedLists | null;
  try {
    lists = env.LISTS?.() ?? null;
  } catch {
    lists = null;
  }
  if (!lists || lists.format !== LISTS_FORMAT || typeof lists.versions !== "object" || typeof lists.corrections !== "object"
    || lists.versions === null || lists.corrections === null) return {reason: "lists_missing"};
  const served = new Set<string>();
  const missed: {reason: string | null} = {reason: null};
  const result = await callLiveTool(name, args, savedFetch(lists, now, served, missed));
  if (missed.reason) return {reason: missed.reason};
  try {
    for (const number of served) {
      if (await copyLatestIssue(env.DB, Number(number)) !== lists.versions[number].latest_issue_date) return {reason: "lists_behind"};
    }
  } catch {
    return {reason: "lists_check_failed"};
  }
  return {result};
}
