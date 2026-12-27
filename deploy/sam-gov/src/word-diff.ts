// Stored description changes are line diffs, and most SAM.gov descriptions are one long line, so a
// one-word edit is stored as the whole old text plus the whole new text. Lookups show the changed words.
const CUT_MARK = "\n... [diff truncated]";
const WORDS_BEFORE = 10;
const WORDS_AFTER = 4;
const MAX_EDITS = 1500;

type Hunk = {old: string; new: string};
type Run = {same: boolean; old: string[]; new: string[]};
export type DescriptionChange = {diff: string; oldLength?: number; newLength?: number};

const words = (s: string) => s.match(/\S+/g) ?? [];
// Python counted these lengths, so count code points, not UTF-16 units.
const codePoints = (s: string) => { let n = 0; for (const _ of s) n++; return n; };

function parse(diff: string): {hunks: Hunk[]; cut: false | "old" | "new"} {
  const isCut = diff.endsWith(CUT_MARK);
  const lines = (isCut ? diff.slice(0, -CUT_MARK.length) : diff).split("\n");
  const hunks: {old: string[]; new: string[]}[] = [];
  let i = lines[0]?.startsWith("--- ") && lines[1]?.startsWith("+++ ") ? 2 : 0;
  let last = "";
  for (; i < lines.length; i++) {
    const line = lines[i];
    if (line.startsWith("@@")) { hunks.push({old: [], new: []}); last = ""; continue; }
    if (!hunks.length) hunks.push({old: [], new: []});
    const h = hunks[hunks.length - 1];
    last = line[0] ?? " ";
    if (last !== "+") h.old.push(line.slice(1));
    if (last !== "-") h.new.push(line.slice(1));
  }
  return {hunks: hunks.map(h => ({old: h.old.join("\n"), new: h.new.join("\n")})), cut: isCut && (last === "+" ? "new" : "old")};
}

/** Myers diff over words. Past MAX_EDITS the text was rewritten: the whole middle counts as replaced. */
function runs(a: string[], b: string[]): Run[] {
  let start = 0, endA = a.length, endB = b.length;
  while (start < endA && start < endB && a[start] === b[start]) start++;
  while (endA > start && endB > start && a[endA - 1] === b[endB - 1]) { endA--; endB--; }
  const n = endA - start, m = endB - start;
  const out: Run[] = [];
  const add = (same: boolean, o: string[], w: string[]) => {
    if (!o.length && !w.length) return;
    const prev = out[out.length - 1];
    if (prev && prev.same === same) { prev.old.push(...o); prev.new.push(...w); }
    else out.push({same, old: [...o], new: [...w]});
  };
  add(true, a.slice(0, start), a.slice(0, start));
  const max = Math.min(n + m, MAX_EDITS);
  const v = new Int32Array(2 * max + 3);
  const at = max + 1;
  const trace: Int32Array[] = [];
  let found = n === 0 || m === 0 ? 0 : -1;
  for (let d = 0; found < 0 && d <= max; d++) {
    trace.push(v.slice(at - d - 1, at + d + 2));
    for (let k = -d; k <= d; k += 2) {
      let x = k === -d || (k !== d && v[at + k - 1] < v[at + k + 1]) ? v[at + k + 1] : v[at + k - 1] + 1;
      while (x < n && x - k < m && a[start + x] === b[start + x - k]) x++;
      v[at + k] = x;
      if (x >= n && x - k >= m) { found = d; break; }
    }
  }
  if (found > 0) {
    const steps: [boolean, number, number, number, number][] = [];
    let x = n, y = m;
    for (let d = found; d >= 0; d--) {
      const row = trace[d], get = (k: number) => row[k + d + 1];
      const k = x - y;
      const pk = d === 0 ? 0 : k === -d || (k !== d && get(k - 1) < get(k + 1)) ? k + 1 : k - 1;
      const px = d === 0 ? 0 : get(pk), py = d === 0 ? 0 : px - pk;
      const sx = d === 0 ? 0 : pk === k + 1 ? px : px + 1;
      if (x > sx) steps.push([true, sx, x, sx - k, y]);
      if (d > 0) steps.push([false, px, sx, py, sx - k]);
      x = px; y = py;
    }
    for (const [same, x0, x1, y0, y1] of steps.reverse()) add(same, a.slice(start + x0, start + x1), b.slice(start + y0, start + y1));
  } else {
    add(false, a.slice(start, endA), b.slice(start, endB));
  }
  add(true, a.slice(endA), a.slice(endA));
  return out;
}

function render(list: Run[]): string[] {
  // A few matching words between two edits read better inside one edit.
  const merged: Run[] = [];
  for (let i = 0; i < list.length; i++) {
    const r = list[i], prev = merged[merged.length - 1];
    if (prev && !prev.same && (!r.same || (r.old.length <= 2 && i < list.length - 1))) {
      prev.old.push(...r.old); prev.new.push(...r.new);
    } else merged.push({same: r.same, old: [...r.old], new: [...r.new]});
  }
  return merged.flatMap((r, i) => {
    if (r.same) return [];
    const before = merged[i - 1]?.old ?? [], after = merged[i + 1]?.old ?? [];
    return [[
      before.length > WORDS_BEFORE ? "..." : "", ...before.slice(-WORDS_BEFORE),
      r.old.length ? `[-${r.old.join(" ")}-]` : "", r.new.length ? `{+${r.new.join(" ")}+}` : "",
      ...after.slice(0, WORDS_AFTER), after.length > WORDS_AFTER ? "..." : "",
    ].filter(Boolean).join(" ")];
  });
}

/** The changed words of each stored description diff, as [-removed-] {+added+} with a few words around them.
 *  A diff cut off when it was stored is completed from another full copy of the same text (the current
 *  description, or a neighboring change), matched on length and opening; if none fits, it says it is cut off. */
export function changedWords(changes: DescriptionChange[], currentDescription?: unknown): string[] {
  const parsed = changes.map(c => ({...parse(c.diff), oldLength: c.oldLength, newLength: c.newLength}));
  const full = new Map<number, string[]>();
  const know = (s: string) => {
    const n = codePoints(s), same = full.get(n);
    if (!same) full.set(n, [s]); else if (!same.includes(s)) same.push(s);
  };
  if (typeof currentDescription === "string") know(currentDescription);
  for (const p of parsed) {
    if (p.hunks.length !== 1) continue;
    if (p.cut !== "old" && codePoints(p.hunks[0].old) === p.oldLength) know(p.hunks[0].old);
    if (!p.cut && codePoints(p.hunks[0].new) === p.newLength) know(p.hunks[0].new);
  }
  const lookup = (length: number | undefined, opening: string) => {
    const hits = (length === undefined ? [] : full.get(length) ?? []).filter(s => s.startsWith(opening));
    return hits.length === 1 ? hits[0] : undefined;
  };
  return parsed.map(p => {
    let {hunks, cut} = p;
    if (cut && hunks.length === 1) {
      const [h] = hunks;
      const oldText = cut === "new" && codePoints(h.old) === p.oldLength ? h.old : lookup(p.oldLength, h.old);
      const newText = h.new ? lookup(p.newLength, h.new) : undefined;
      if (oldText !== undefined && newText !== undefined) { hunks = [{old: oldText, new: newText}]; cut = false; }
    }
    const out = hunks.flatMap((h, i) => {
      const a = words(h.old), b = words(h.new);
      if (!cut || i < hunks.length - 1) return render(runs(a, b));
      // The stored text stops partway: its last word may be half a word, and old words with no
      // counterpart after that point were not necessarily removed.
      if (cut === "new") b.pop(); else a.pop();
      const list = runs(a, b), tail = list[list.length - 1];
      if (tail && !tail.same) { tail.old = []; if (cut === "old") tail.new = []; if (!tail.new.length) list.pop(); }
      return render(list);
    });
    if (cut) out.push("[later changes in this edit were not stored; compare with the current description]");
    return out.length ? out.join("\n") : "[only spacing or line breaks changed]";
  });
}
