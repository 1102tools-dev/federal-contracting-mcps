import {ToolError, type Database} from "./public-types.ts";

// Keep the SQL and JavaScript character transformations identical. SQLite lower()
// folds ASCII; query-specific Unicode case pairs below cover the compared letters.
const PUNCTUATION = `!"#$%'()*+,-./:;<=>?@[\\]^_\x60{|}~` + "‐‑‒–—―−‘’‚‛“”„‟«»‹›·•…，。、（）［］｛｝：；！？／＼";
const SPACES = "\t\n\r\v\f\u00a0\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a\u202f\u205f\u3000";
const SUFFIXES = ["inc", "llc", "corp", "corporation", "co", "company", "ltd", "lp", "pllc", "the"];
const quote = (s: string) => "'" + s.replaceAll("'", "''") + "'";
export function nameWords(value: string): string[] {
  let s = value.toLowerCase().replaceAll("&", "and");
  for (const c of PUNCTUATION) s = s.replaceAll(c, "");
  for (const c of SPACES) s = s.replaceAll(c, " ");
  return s.split(/ +/).filter(w => w && !SUFFIXES.includes(w));
}
export function normalizedName(value: string): string {return nameWords(value).join("");}

export function compactSQL(column: string, query: string): string {return normalizedSQL(column, query, false);}
/** The name normalized as compactSQL does (punctuation and company suffixes removed), with its words still
 *  separated by spaces and a space at each end: ' ' || key finds key only at the start of a word, and
 *  replace(value, ' ', '') is compactSQL's value. */
export function spacedSQL(column: string, query: string): string {return normalizedSQL(column, query, true);}
/** The name's words as SAM.gov's exclusion name search reads them: lowercase, with punctuation, hyphens and "&" as
 *  word breaks and nothing dropped, a space between words and at each end. ' ' || word || ' ' finds a whole word;
 *  queryWords() splits a query the same way. */
export function wordsSQL(column: string, query: string): string {return normalizedSQL(column, query, true, true);}
export function queryWords(query: string): string[] {
  let s = query.toLowerCase().replaceAll("&", " ");
  for (const c of PUNCTUATION) s = s.replaceAll(c, " ");
  for (const c of SPACES) s = s.replaceAll(c, " ");
  return [...new Set(s.split(/ +/).filter(Boolean))];
}
/** An index match for a record holding every word of the query in any order: each word's own trigrams (the index
 *  holds names run together, without company suffixes). Undefined when no word gives a trigram. */
export function wordsTrigramMatch(query: string): string | undefined {
  const grams = [...new Set(queryWords(query).filter(w => !SUFFIXES.includes(w)).flatMap(w => {
    const chars = [...w];
    return Array.from({length: Math.max(0, chars.length - 2)}, (_, i) => chars.slice(i, i + 3).join(""));
  }))];
  if (!grams.length) return undefined;
  const selected = grams.length <= MAX_TRIGRAM_TERMS ? grams
    : Array.from({length: MAX_TRIGRAM_TERMS}, (_, i) => grams[Math.round(i * (grams.length - 1) / (MAX_TRIGRAM_TERMS - 1))]);
  return selected.map(gram => `"${gram.replaceAll('"', '""')}"`).join(" AND ");
}
/** A GLOB pattern finding word anywhere in lower(text) (non-ASCII letters in either case). */
export function wordGlob(word: string): string {
  return "*" + [...word].map(c => c.charCodeAt(0) > 127 && c.toUpperCase() !== c ? `[${c}${c.toUpperCase()}]` : c.replace(/[*?[\]]/g, m => `[${m}]`)).join("") + "*";
}
function normalizedSQL(column: string, query: string, spaced: boolean, words = false): string {
  const operations: ((value: string) => string)[] = [];
  const replace = (from: string, to: string) => operations.push(value => `replace(${value}, ${quote(from)}, ${quote(to)})`);
  for (const c of new Set(query.toLowerCase())) if (c.charCodeAt(0) > 127 && c.toUpperCase() !== c) replace(c.toUpperCase(), c);
  replace("&", words ? " " : "and");
  for (const c of PUNCTUATION) replace(c, words ? " " : "");
  for (const c of SPACES) replace(c, " ");
  operations.push(value => `(' ' || ${value} || ' ')`);
  if (!words) for (const suffix of SUFFIXES) for (let n = 0; n < 7; n++) replace(` ${suffix} `, " ");
  if (!spaced) replace(" ", "");
  // D1 limits each expression tree to depth 100. Small scalar stages keep
  // arbitrary input below that limit; LIMIT prevents flattening the stages.
  let stage = `SELECT lower(coalesce(${column}, '')) AS value LIMIT 1`;
  for (let i = 0; i < operations.length; i += 30) {
    let value = "value";
    for (const operation of operations.slice(i, i + 30)) value = operation(value);
    stage = `SELECT ${value} AS value FROM (${stage}) LIMIT 1`;
  }
  return `(SELECT value FROM (${stage}))`;
}

function globCharacters(value: string): string {
  return [...value].map(c => c.charCodeAt(0) > 127 && c.toUpperCase() !== c ? `[${c}${c.toUpperCase()}]` : c).join("*");
}
export function fastGlobPredicate(column: string, query: string): {sql: string; values: unknown[]} {
  const compact = normalizedName(query);
  if (!compact || nameWords(query).every(w => w === "and")) throw new ToolError("Name must contain a meaningful name beyond punctuation and company suffixes.");
  const chars = [...compact];
  if (chars.length < 2) throw new ToolError("Name must contain a meaningful name of at least 2 characters beyond punctuation and company suffixes (or add another filter).");
  const lowered = `lower(replace(coalesce(${column}, ''), '&', 'and'))`;
  if (chars.length === 2) {
    // For 2-char names (e.g. "GE Corp" -> "ge", "3M Company" -> "3m"), "*g*e*"
    // matches ~500k unrelated names ("Technologies", "Management") and blows D1
    // CPU. Restrict to adjacent chars or 1-2 non-alphanumeric separators.
    const a = globCharacters(chars[0]), b = globCharacters(chars[1]);
    return {
      sql: `(${lowered} GLOB ? OR ${lowered} GLOB ? OR ${lowered} GLOB ?)`,
      values: [`*${a}${b}*`, `*${a}[^a-z0-9]${b}*`, `*${a}[^a-z0-9][^a-z0-9]${b}*`],
    };
  }
  const pattern = "*" + globCharacters(chars.slice(0, 8).join("")) + "*";
  return {sql: `${lowered} GLOB ?`, values: [pattern]};
}

export function namePredicate(columns: string[], query: string) {
  const compact = normalizedName(query);
  if (!compact || nameWords(query).every(w => w === "and")) throw new ToolError("Name must contain a meaningful name beyond punctuation and company suffixes.");
  if ([...compact].length < 2) throw new ToolError("Name must contain a meaningful name of at least 2 characters beyond punctuation and company suffixes (or add another filter).");
  // Cheap subsequence prefilter preserves punctuation/spacing variants. Only
  // survivors pay for the full normalization; no new columns or indexes.
  const values: unknown[] = [];
  const sql = columns.map(column => {
    const pre = fastGlobPredicate(column, query);
    values.push(...pre.values, compact);
    return `(${pre.sql} AND instr(${compactSQL(column, query)}, ?) > 0)`;
  }).join(" OR ");
  return {sql: `(${sql})`, values};
}

function distance(a: string, b: string, limit: number): number {
  if (Math.abs(a.length - b.length) > limit) return limit + 1;
  let previous = Array.from({length: b.length + 1}, (_, i) => i);
  for (let i = 1; i <= a.length; i++) {
    const current = Array(b.length + 1).fill(limit + 1); current[0] = i;
    for (let j = Math.max(1, i - limit); j <= Math.min(b.length, i + limit); j++) {
      current[j] = Math.min(previous[j] + 1, current[j - 1] + 1, previous[j - 1] + Number(a[i - 1] !== b[j - 1]));
    }
    previous = current;
  }
  return previous[b.length];
}
export async function possibleNameMatches(db: Database, options: {
  table: "entities" | "exclusions"; kind: "entities" | "exclusions";
  columns: string[]; projection: string[]; where: string[]; values: unknown[];
  query: string; snapshot: Record<string, any>; nameIndexDb?: Database;
}) {
  const {table, kind, columns, projection, where, values, query, snapshot, nameIndexDb} = options;
  const key = normalizedName(query), words = nameWords(query);
  const stdNote = "Possible matches, not confirmed. Bounded close-name suggestions are not an exhaustive search or an identity, exclusion, registration or eligibility determination. Compare identifiers and addresses; confirm current status on SAM.gov.";
  // Bounded candidate exploration, not a second exact/identity determination.
  const anchors = [...new Set([key.slice(0, 2), key.slice(-2), ...words.filter(w => w.length >= 3).map(w => w.slice(0, 3))])].filter(a => a.length >= 2);
  if (!anchors.length) return {possibleMatches: [], possibleMatchCandidatesTruncated: false, possibleMatchNote: "No close candidates found. No match is not a clearance; verify identifiers and current SAM.gov status."};

  // When the trigram name index is configured, narrow candidates via selective
  // FTS5 multi-trigram anchors (full-word conjunctions for >=4-char words plus
  // 4-5 char prefix/suffix windows so single-character typos never drown in
  // 50,000-row single-trigram hits under LIMIT 500).
  // The bounded candidate read (up to 501 rows by coarse anchors), from the index's candidates or the whole table.
  const coarse = columns.flatMap(column => anchors.map(() => `instr(lower(replace(coalesce(${column}, ''), '&', 'and')), ?) > 0`)).join(" OR ");
  const prefix = [...key].slice(0, 3).join("");
  const priority = `max(${columns.map(column => `CASE WHEN lower(replace(coalesce(${column}, ''), '&', 'and')) GLOB ? THEN 1000 ELSE 0 END`).join(", ")}) + max(${columns.map(column => `CASE WHEN lower(replace(coalesce(${column}, ''), '&', 'and')) GLOB ? THEN 100 ELSE 0 END`).join(", ")})`;
  const candidateParams = () => [...values, ...columns.flatMap(() => anchors), ...columns.map(() => globCharacters([...key].slice(0, 8).join("")) + "*"), ...columns.map(() => globCharacters(prefix) + "*")];
  const fields = projection.map(c => `${quote(c)}, ${c}`).join(", ");
  const candidatesCte = (fromClause: string) => `candidates AS (SELECT ${projection.map(c => `${table}.${c}`).join(", ")} FROM ${fromClause} WHERE ${[...where, `(${coarse})`, `NOT EXISTS(SELECT 1 FROM public_refresh_runs WHERE kind='${kind}' AND state='applying')`].join(" AND ")}
    ORDER BY (${priority}) DESC, ${columns[0]} COLLATE NOCASE LIMIT 501)`;
  const candidatesColumns = `(SELECT json_group_array(json_object(${fields})) FROM candidates) AS candidates,
    EXISTS(SELECT 1 FROM public_refresh_runs WHERE kind='${kind}' AND state='applying') AS refreshing,
    s.* FROM extract_status s WHERE kind='${kind}'`;
  let indexedIds: string | undefined;
  let trigramTruncated = false;
  const degradedNote = "Close-name suggestions are temporarily unavailable because the name index is unavailable or out of sync with the current extract. Confirm current status on SAM.gov.";
  if (nameIndexDb) {
    const triExprs: string[] = [];
    const seenExpr = new Set<string>();
    const addExpr = (expr: string | undefined) => {
      if (expr && !seenExpr.has(expr)) {
        seenExpr.add(expr);
        triExprs.push(expr);
      }
    };
    const meaningful = [...new Set(words.filter(w => w !== "and" && [...w].length >= 4))];
    const firstWord = meaningful[0];
    const otherWords = meaningful.slice(1).sort((a, b) => [...b].length - [...a].length);
    if (firstWord) {
      addExpr(trigramMatch(firstWord));
      const chars = [...firstWord];
      if (chars.length >= 5) {
        addExpr(trigramMatch(chars.slice(0, 5).join("")));
        addExpr(trigramMatch(chars.slice(-5).join("")));
      } else {
        addExpr(trigramMatch(chars.slice(0, 3).join("")));
        addExpr(trigramMatch(chars.slice(-3).join("")));
      }
    }
    for (const w of otherWords) addExpr(trigramMatch(w));
    if (!triExprs.length) {
      const keyChars = [...key];
      if (keyChars.length >= 3) {
        addExpr(trigramMatch(keyChars.slice(0, 3).join("")));
        addExpr(trigramMatch(keyChars.slice(-3).join("")));
      }
    }
    // D1 enforces a strict compound SELECT term limit (max 5); keep <= 4 anchors.
    const activeExprs = triExprs.slice(0, 4);
    if (!activeExprs.length) {
      return {possibleMatches: [], possibleMatchNote: stdNote, possibleMatchCandidatesTruncated: false};
    }
    const unionSql = activeExprs
      .map((_, idx) => `SELECT rowid, ${idx} AS anchor_idx FROM (SELECT rowid FROM ${kind}_name_index WHERE ${kind}_name_index MATCH ? LIMIT 500)`)
      .join(" UNION ALL ");
    // The origin's copy has its name index in the same database: the index lookup and the candidate read go in one
    // request. The answer is the one the two-step reads give (the same anchors, candidates and checks).
    let folded: Record<string, any> | undefined;
    if (nameIndexDb === db) {
      try {
        folded = (await db.prepare(`WITH pairs AS MATERIALIZED (${unionSql}),
          ids AS MATERIALIZED (SELECT DISTINCT rowid AS value FROM pairs),
          ${candidatesCte("ids AS c CROSS JOIN " + table + " ON " + table + ".rowid = c.value")}
          SELECT (SELECT json_group_array(json_array(rowid, anchor_idx)) FROM pairs) AS pairs,
            (SELECT source_sha FROM name_index_status WHERE kind = '${kind}') AS idx_sha,
            (SELECT source_loaded_at FROM name_index_status WHERE kind = '${kind}') AS idx_loaded_at,
            ${candidatesColumns}`).bind(...activeExprs, ...candidateParams()).all<Record<string, any>>()).results[0];
      } catch {
        folded = undefined;
      }
    }
    try {
      const idxRow = nameIndexDb === db
        ? folded && {sha256: folded.idx_sha, loaded_at: folded.idx_loaded_at, pairs: folded.pairs}
        : (await nameIndexDb.prepare(
          `SELECT s.source_sha AS sha256, s.source_loaded_at AS loaded_at,
            (SELECT json_group_array(json_array(rowid, anchor_idx)) FROM (${unionSql})) AS pairs
           FROM name_index_status s WHERE s.kind = ?`
        ).bind(...activeExprs, kind).all<Record<string, any>>()).results[0];
      if (nameIndexDb === db && !idxRow) throw new Error("folded name index read failed");
      if (idxRow?.sha256 && idxRow.sha256 === snapshot.sha256 && idxRow.loaded_at === snapshot.loaded_at) {
        const pairs = JSON.parse(idxRow.pairs) as [number, number][];
        const anchorCounts = new Map<number, number>();
        const uniqueIds = new Set<number>();
        for (const [rid, aIdx] of pairs) {
          uniqueIds.add(rid);
          anchorCounts.set(aIdx, (anchorCounts.get(aIdx) ?? 0) + 1);
        }
        for (const count of anchorCounts.values()) {
          if (count >= 500) trigramTruncated = true;
        }
        const ids = [...uniqueIds];
        if (!ids.length) {
          return {possibleMatches: [], possibleMatchNote: stdNote, possibleMatchCandidatesTruncated: false};
        }
        indexedIds = JSON.stringify(ids);
      }
    } catch {
      // Index query failed: for the 900k-row entities table, skip the full scan
      // rather than stalling for 27s; exclusions is smaller and can fall back.
      if (table === "entities") {
        return {possibleMatches: [], possibleMatchNote: degradedNote, possibleMatchCandidatesTruncated: false, possibleMatchDegraded: true};
      }
    }
    if (!indexedIds && table === "entities") {
      return {possibleMatches: [], possibleMatchNote: degradedNote, possibleMatchCandidatesTruncated: false, possibleMatchDegraded: true};
    }
    // The folded read already holds the candidates from these index matches.
    if (indexedIds && folded) return rankCandidates(folded);
  }

  const fromClause = indexedIds ? `json_each(?) AS c CROSS JOIN ${table} ON ${table}.rowid = c.value` : table;
  const result = (await db.prepare(`WITH ${candidatesCte(fromClause)}
    SELECT ${candidatesColumns}`).bind(...(indexedIds ? [indexedIds] : []), ...candidateParams()).all<Record<string, any>>()).results[0];
  return rankCandidates(result);

  function rankCandidates(result: Record<string, any> | undefined) {
  if (!result || result.refreshing || result.sha256 !== snapshot.sha256 || result.loaded_at !== snapshot.loaded_at) {
    throw new ToolError("SAM.gov name search is refreshing. Try again in about 10 minutes; confirm current status on SAM.gov.");
  }
  const candidates = JSON.parse(result.candidates) as Record<string, any>[];
  const limit = Math.min(6, Math.max(2, Math.ceil(key.length * 0.2)));
  const ranked = candidates.map(row => {
    const names = table === "entities" ? [row.legal_business_name, row.dba_name] : [row.name, [row.first_name, row.middle_name, row.last_name].filter(Boolean).join(" ")];
    let similarity = 0, matched_name = "";
    for (const raw of names) if (raw) {
      const candidate = normalizedName(raw);
      const d = distance(key, candidate, limit);
      let score = d <= limit ? 1 - d / Math.max(key.length, candidate.length) : 0;
      // A missing middle name or omitted business descriptor can be a useful
      // candidate, but never becomes a confirmed match.
      const meaningfulWords = [...new Set(words.filter(w => w.length > 2 && w !== "and"))];
      const candidateWords = [...new Set(nameWords(raw).filter(w => w.length > 2 && w !== "and"))];
      const overlap = meaningfulWords.filter(w => candidateWords.includes(w)).length;
      if (meaningfulWords.length >= 2 && overlap >= 2 && overlap / meaningfulWords.length >= 0.66) score = Math.max(score, 0.7 + 0.2 * overlap / Math.max(meaningfulWords.length, candidateWords.length));
      if (score > similarity) {similarity = score; matched_name = raw;}
    }
    return {label: "possible matches, not confirmed", matched_name, similarity: Math.round(similarity * 100) / 100,
      uei: row.uei ?? null, cage_code: row.cage_code ?? null, state: row.state ?? null, city: row.city ?? null, zip_code: row.zip_code ?? null, address_line_1: row.address_line_1 ?? null,
      ...(table === "exclusions" ? {exclusion_id: row.exclusion_id, classification: row.classification} : {entity_id: row.entity_id})};
  }).filter(row => row.similarity >= 0.65).sort((a, b) => b.similarity - a.similarity || a.matched_name.localeCompare(b.matched_name)).slice(0, 5);
  return {possibleMatches: ranked, possibleMatchNote: "Possible matches, not confirmed. Bounded close-name suggestions are not an exhaustive search or an identity, exclusion, registration or eligibility determination. Compare identifiers and addresses; confirm current status on SAM.gov.", possibleMatchCandidatesTruncated: trigramTruncated || (ranked.length > 0 && candidates.length === 501)};
  }
}

// Trigram name index (separate sam-gov-name-index D1). It only narrows the
// rows that namePredicate then checks exactly, so results never change.
// Queries shorter than 3 characters, very broad queries, a missing index or an
// index built for another source generation all fall back to the full scan.
export const NAME_INDEX_MAX_CANDIDATES = 10000;
export type NameIndexCandidates = {ids: string; sha256: string; loadedAt: string};

export const MAX_TRIGRAM_TERMS = 24;

export function trigramMatch(query: string): string | undefined {
  const key = [...normalizedName(query)];
  if (key.length < 3) return undefined;
  const grams: string[] = [];
  const seen = new Set<string>();
  for (let i = 0; i + 3 <= key.length; i++) {
    const gram = key.slice(i, i + 3).join("");
    if (!seen.has(gram)) { seen.add(gram); grams.push(gram); }
  }
  const selected = grams.length <= MAX_TRIGRAM_TERMS
    ? grams
    : Array.from({length: MAX_TRIGRAM_TERMS}, (_, i) => grams[Math.round(i * (grams.length - 1) / (MAX_TRIGRAM_TERMS - 1))]);
  return selected.map(gram => `"${gram.replaceAll('"', '""')}"`).join(" AND ");
}

/** marker: a name_index_status kind that must describe the same load as kind's own row, written by a loader whose
 *  index holds something an older index lacks (EXCLUSION_XREF_MARKER: the exclusions' cross-reference names).
 *  Without it the index cannot be trusted for that search, which then reads the table itself. */
export async function nameIndexCandidates(indexDb: Database | undefined, kind: "entities" | "exclusions", query: string, marker?: string, fts?: string): Promise<NameIndexCandidates | undefined> {
  const match = fts ?? trigramMatch(query);
  if (!indexDb || !match) return undefined;
  try {
    const row = (await indexDb.prepare(`SELECT s.source_sha AS sha256, s.source_loaded_at AS loaded_at,
      (SELECT json_group_array(rowid) FROM (SELECT rowid FROM ${kind}_name_index WHERE ${kind}_name_index MATCH ? LIMIT ?)) AS ids${marker ? `,
      (SELECT m.source_sha || ' ' || m.source_loaded_at FROM name_index_status m WHERE m.kind = '${marker}') AS marker` : ""}
      FROM name_index_status s WHERE s.kind = ?`).bind(match, NAME_INDEX_MAX_CANDIDATES + 1, kind).all<Record<string, any>>()).results[0];
    if (!row?.sha256) return undefined;
    if (marker && row.marker !== `${row.sha256} ${row.loaded_at}`) return undefined;
    const ids = JSON.parse(row.ids) as number[];
    if (ids.length > NAME_INDEX_MAX_CANDIDATES) return undefined;
    return {ids: JSON.stringify(ids), sha256: row.sha256, loadedAt: row.loaded_at};
  } catch {
    return undefined; // Index unavailable: the exact scan still answers.
  }
}

/** The name-index lookup folded into the main query, for a copy whose name index is in the same database (the
 *  origin server's): one round trip instead of two. It finds the same candidates as nameIndexCandidates (one
 *  MATCH per spelling, each capped at NAME_INDEX_MAX_CANDIDATES + 1), and the row reports each spelling's candidate
 *  count and the load the index was built from. foldedIndexUsable then says whether the index could be used, exactly
 *  when the two-step lookup would have used it; when it could not, the search runs again without it. */
export type FoldedNameIndex = {cte: string; params: string[]; source: (table: string, alias?: string) => string; columns: string; spellings: number; marker?: string};
/** extra: more FTS match expressions (wordsTrigramMatch), looked up as further spellings. */
export function foldedNameIndex(kind: "entities" | "exclusions", queries: string[], marker?: string, extra: (string | undefined)[] = []): FoldedNameIndex | undefined {
  const matches = [...queries.map(trigramMatch), ...extra];
  if (!matches.length || matches.some(m => !m)) return undefined;
  const lookup = `SELECT rowid AS value FROM ${kind}_name_index WHERE ${kind}_name_index MATCH ? LIMIT ${NAME_INDEX_MAX_CANDIDATES + 1}`;
  const parts = matches.length === 1
    ? [`name_idx_0 AS MATERIALIZED (${lookup})`, "name_idx AS (SELECT value FROM name_idx_0)"]
    : [...matches.map((_, i) => `name_idx_${i} AS MATERIALIZED (${lookup})`),
      `name_idx AS MATERIALIZED (${matches.map((_, i) => `SELECT value FROM name_idx_${i}`).join(" UNION ")})`];
  const status = (column: string) => `(SELECT ${column} FROM name_index_status WHERE kind = '${kind}')`;
  return {
    cte: parts.join(", "),
    params: matches as string[],
    source: (table, alias) => `name_idx AS c CROSS JOIN ${table}${alias ? ` ${alias}` : ""} ON ${alias ?? table}.rowid = c.value`,
    // COUNT(value), not COUNT(*): the origin's authorizer refuses a read of a CTE that names none of its columns.
    columns: [...matches.map((_, i) => `(SELECT COUNT(value) FROM name_idx_${i}) AS name_idx_n${i}`),
      `${status("source_sha")} AS name_idx_sha`, `${status("source_loaded_at")} AS name_idx_loaded_at`,
      ...(marker ? [`(SELECT source_sha || ' ' || source_loaded_at FROM name_index_status WHERE kind = '${marker}') AS name_idx_marker`] : [])].join(", "),
    spellings: matches.length,
    ...(marker ? {marker} : {}),
  };
}

/** Whether a folded lookup's candidates could be used for this row's snapshot; removes its bookkeeping columns. */
export function foldedIndexUsable(folded: FoldedNameIndex, row: Record<string, any> | undefined): boolean {
  if (!row) return false;
  const counts = Array.from({length: folded.spellings}, (_, i) => Number(row[`name_idx_n${i}`]));
  const usable = Boolean(row.name_idx_sha) && counts.every(n => n <= NAME_INDEX_MAX_CANDIDATES)
    && row.name_idx_sha === row.sha256 && row.name_idx_loaded_at === row.loaded_at
    && (!folded.marker || row.name_idx_marker === `${row.sha256} ${row.loaded_at}`);
  for (const key of Object.keys(row)) if (key.startsWith("name_idx_")) delete row[key];
  return usable;
}

/** True when the index was built from the snapshot the search actually read. */
export const nameIndexMatches = (candidates: NameIndexCandidates | undefined, snapshot: Record<string, any> | undefined) =>
  !candidates || (snapshot?.sha256 === candidates.sha256 && snapshot?.loaded_at === candidates.loadedAt);
