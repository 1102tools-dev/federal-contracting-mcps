// User keywords as an FTS5 query over title, description, opportunity number,
// agency name and assistance listing number: every word and quoted phrase must
// match. Every term is a quoted string of letters and digits, so nothing a
// caller types is read as query syntax.
import {ToolError} from "./args.ts";

/** The index splits words at punctuation only, so "COVID19" and "COVID-19" are different words. A bare word
 * that joins letters and digits also matches the split spelling, and the reverse; a hyphenated word of
 * letters also matches the joined one ("co-operative", "cooperative"). Splits that leave a lone letter
 * beside a lone digit ("B2") are left as typed: they mostly match outline numbers. */
function otherSpelling(parts: string[], word: string): string | null {
  if (parts.length === 1) {
    const split = parts[0].split(/(?<=\p{L})(?=\p{N})|(?<=\p{N})(?=\p{L})/u);
    if (split.length !== 2 || split.some(part => /^[ai]$/i.test(part)) || (split[0].length === 1 && split[1].length === 1)) return null;
    return split.join(" ");
  }
  const bare = word.replace(/^[^\p{L}\p{N}]+|[^\p{L}\p{N}]+$/gu, "");
  return /^\p{L}{2,}(?:-\p{L}{2,})+$/u.test(bare) || /^(?:\p{L}{2,}-\p{N}+|\p{N}+-\p{L}{2,})$/u.test(bare) ? parts.join("") : null;
}

export function keywordQuery(keywords: string): {match: string; notes: string[]} {
  const terms: string[] = [];
  const dropped = new Set<string>();
  for (const [, phrase, word] of keywords.matchAll(/["\u201c\u201d]([^"\u201c\u201d]*)["\u201c\u201d]|(\S+)/g)) {
    const text = (phrase ?? word).replace(/[^\p{L}\p{N}\p{M}]+/gu, " ").trim();
    if (!text) continue;
    // Models often write "a AND b"; every word is already required.
    if (word !== undefined && /^(?:AND|OR|NOT|NEAR)$/.test(text)) {
      if (text !== "AND") dropped.add(text);
      continue;
    }
    const parts = text.split(" ");
    const other = word === undefined ? null : otherSpelling(parts, word);
    terms.push(other ? `("${parts.join(" ")}" OR "${other}")` : `"${parts.join(" ")}"`);
  }
  if (!terms.length) throw new ToolError("keywords has no searchable words. Use words or numbers, e.g. rural health.");
  return {
    match: terms.join(" AND "),
    notes: dropped.size ? [`${[...dropped].join(" and ")} ${dropped.size === 1 ? "was" : "were"} ignored in keywords: every word must match. Run separate searches for alternatives.`] : [],
  };
}
