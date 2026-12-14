// Zero-dependency eCFR XML parser and clean-text converter, mirroring
// servers/ecfr-mcp/src/ecfr_mcp/_xml_text.py.
import {ECFR_SITE, TABLE_NOTE} from "./assemble.ts";

type Obj = Record<string, any>;

const NAMED_ENTITIES: Record<string, string> = {
  AElig: "\u00c6", Aacute: "\u00c1", Acirc: "\u00c2", Agrave: "\u00c0", Alpha: "\u0391", Aring: "\u00c5", Atilde: "\u00c3", Auml: "\u00c4",
  Beta: "\u0392", Ccedil: "\u00c7", Chi: "\u03a7", Dagger: "\u2021", Delta: "\u0394", ETH: "\u00d0", Eacute: "\u00c9", Ecirc: "\u00ca",
  Egrave: "\u00c8", Epsilon: "\u0395", Eta: "\u0397", Euml: "\u00cb", Gamma: "\u0393", Iacute: "\u00cd", Icirc: "\u00ce", Igrave: "\u00cc",
  Iota: "\u0399", Iuml: "\u00cf", Kappa: "\u039a", Lambda: "\u039b", Mu: "\u039c", Ntilde: "\u00d1", Nu: "\u039d", OElig: "\u0152",
  Oacute: "\u00d3", Ocirc: "\u00d4", Ograve: "\u00d2", Omega: "\u03a9", Omicron: "\u039f", Oslash: "\u00d8", Otilde: "\u00d5", Ouml: "\u00d6",
  Phi: "\u03a6", Pi: "\u03a0", Prime: "\u2033", Psi: "\u03a8", Rho: "\u03a1", Scaron: "\u0160", Sigma: "\u03a3", THORN: "\u00de",
  Tau: "\u03a4", Theta: "\u0398", Uacute: "\u00da", Ucirc: "\u00db", Ugrave: "\u00d9", Upsilon: "\u03a5", Uuml: "\u00dc", Xi: "\u039e",
  Yacute: "\u00dd", Yuml: "\u0178", Zeta: "\u0396", aacute: "\u00e1", acirc: "\u00e2", acute: "\u00b4", aelig: "\u00e6", agrave: "\u00e0",
  alefsym: "\u2135", alpha: "\u03b1", amp: "&", and: "\u2227", ang: "\u2220", apos: "'", aring: "\u00e5", asymp: "\u2248",
  atilde: "\u00e3", auml: "\u00e4", bdquo: "\u201e", beta: "\u03b2", brvbar: "\u00a6", bull: "\u2022", cap: "\u2229", ccedil: "\u00e7",
  cedil: "\u00b8", cent: "\u00a2", chi: "\u03c7", circ: "\u02c6", clubs: "\u2663", cong: "\u2245", copy: "\u00a9", crarr: "\u21b5",
  cup: "\u222a", curren: "\u00a4", dArr: "\u21d3", dagger: "\u2020", darr: "\u2193", deg: "\u00b0", delta: "\u03b4", diams: "\u2666",
  divide: "\u00f7", eacute: "\u00e9", ecirc: "\u00ea", egrave: "\u00e8", empty: "\u2205", emsp: "\u2003", ensp: "\u2002", epsilon: "\u03b5",
  equiv: "\u2261", eta: "\u03b7", eth: "\u00f0", euml: "\u00eb", euro: "\u20ac", exist: "\u2203", fnof: "\u0192", forall: "\u2200",
  frac12: "\u00bd", frac14: "\u00bc", frac34: "\u00be", frasl: "\u2044", gamma: "\u03b3", ge: "\u2265", gt: ">", hArr: "\u21d4",
  harr: "\u2194", hearts: "\u2665", hellip: "\u2026", iacute: "\u00ed", icirc: "\u00ee", iexcl: "\u00a1", igrave: "\u00ec", image: "\u2111",
  infin: "\u221e", int: "\u222b", iota: "\u03b9", iquest: "\u00bf", isin: "\u2208", iuml: "\u00ef", kappa: "\u03ba", lArr: "\u21d0",
  lambda: "\u03bb", lang: "\u2329", laquo: "\u00ab", larr: "\u2190", lceil: "\u2308", ldquo: "\u201c", le: "\u2264", lfloor: "\u230a",
  lowast: "\u2217", loz: "\u25ca", lrm: "\u200e", lsaquo: "\u2039", lsquo: "\u2018", lt: "<", macr: "\u00af", mdash: "\u2014",
  micro: "\u00b5", middot: "\u00b7", minus: "\u2212", mu: "\u03bc", nabla: "\u2207", nbsp: "\u00a0", ndash: "\u2013", ne: "\u2260",
  ni: "\u220b", not: "\u00ac", notin: "\u2209", nsub: "\u2284", ntilde: "\u00f1", nu: "\u03bd", oacute: "\u00f3", ocirc: "\u00f4",
  oelig: "\u0153", ograve: "\u00f2", oline: "\u203e", omega: "\u03c9", omicron: "\u03bf", oplus: "\u2295", or: "\u2228", ordf: "\u00aa",
  ordm: "\u00ba", oslash: "\u00f8", otilde: "\u00f5", otimes: "\u2297", ouml: "\u00f6", para: "\u00b6", part: "\u2202", permil: "\u2030",
  perp: "\u22a5", phi: "\u03c6", pi: "\u03c0", piv: "\u03d6", plusmn: "\u00b1", pound: "\u00a3", prime: "\u2032", prod: "\u220f",
  prop: "\u221d", psi: "\u03c8", quot: '"', rArr: "\u21d2", radic: "\u221a", rang: "\u232a", raquo: "\u00bb", rarr: "\u2192",
  rceil: "\u2309", rdquo: "\u201d", real: "\u211c", reg: "\u00ae", rfloor: "\u230b", rho: "\u03c1", rlm: "\u200f", rsaquo: "\u203a",
  rsquo: "\u2019", sbquo: "\u201a", scaron: "\u0161", sdot: "\u22c5", sect: "\u00a7", shy: "\u00ad", sigma: "\u03c3", sigmaf: "\u03c2",
  sim: "\u223c", spades: "\u2660", sub: "\u2282", sube: "\u2286", sum: "\u2211", sup: "\u2283", sup1: "\u00b9", sup2: "\u00b2",
  sup3: "\u00b3", supe: "\u2287", szlig: "\u00df", tau: "\u03c4", there4: "\u2234", theta: "\u03b8", thetasym: "\u03d1", thinsp: "\u2009",
  thorn: "\u00fe", tilde: "\u02dc", times: "\u00d7", trade: "\u2122", uArr: "\u21d1", uacute: "\u00fa", uarr: "\u2191", ucirc: "\u00fb",
  ugrave: "\u00f9", uml: "\u00a8", upsih: "\u03d2", upsilon: "\u03c5", uuml: "\u00fc", weierp: "\u2118", xi: "\u03be", yacute: "\u00fd",
  yen: "\u00a5", yuml: "\u00ff", zeta: "\u03b6", zwj: "\u200d", zwnj: "\u200c",
};

const ENTITY_RE = /&(?:#x([0-9a-fA-F]+)|#(\d+)|([A-Za-z][A-Za-z0-9]*));/g;

/** Decode XML and common HTML character/named entities. */
export function unescapeHtml(text: string): string {
  return text.replace(ENTITY_RE, (full, hex: string | undefined, dec: string | undefined, name: string | undefined) => {
    if (hex !== undefined) {
      const cp = parseInt(hex, 16);
      return Number.isFinite(cp) && cp >= 0 && cp <= 0x10ffff ? String.fromCodePoint(cp) : full;
    }
    if (dec !== undefined) {
      const cp = parseInt(dec, 10);
      return Number.isFinite(cp) && cp >= 0 && cp <= 0x10ffff ? String.fromCodePoint(cp) : full;
    }
    if (name !== undefined && Object.hasOwn(NAMED_ENTITIES, name)) {
      return NAMED_ENTITIES[name];
    }
    return full;
  });
}

interface XmlElement {
  tag: string;
  attrs: Record<string, string>;
  text: string;
  tail: string;
  children: XmlElement[];
}

const DECL_RE = /^\s*<\?xml[^>]*\?>/i;

function parseAttrs(raw: string): Record<string, string> {
  const attrs: Record<string, string> = {};
  const attrRe = /([A-Za-z_][\w:.-]*)\s*=\s*(?:"([^"]*)"|'([^']*)')/g;
  let m: RegExpExecArray | null;
  while ((m = attrRe.exec(raw)) !== null) {
    attrs[m[1]] = unescapeHtml(m[2] ?? m[3] ?? "");
  }
  return attrs;
}

/** Minimal recursive-descent XML parser producing an ElementTree-shaped tree. */
function parseXmlTree(input: string): XmlElement | null {
  const len = input.length;
  let pos = 0;
  const stack: XmlElement[] = [];
  let root: XmlElement | null = null;
  let lastClosed: XmlElement | null = null;

  const appendText = (chunk: string) => {
    if (!chunk) return;
    const decoded = unescapeHtml(chunk);
    if (lastClosed !== null) {
      lastClosed.tail += decoded;
    } else if (stack.length > 0) {
      stack[stack.length - 1].text += decoded;
    }
  };

  while (pos < len) {
    const lt = input.indexOf("<", pos);
    if (lt === -1) {
      appendText(input.slice(pos));
      break;
    }
    if (lt > pos) {
      appendText(input.slice(pos, lt));
    }
    if (input.startsWith("<!--", lt)) {
      const end = input.indexOf("-->", lt + 4);
      if (end === -1) return null;
      pos = end + 3;
      continue;
    }
    if (input.startsWith("<![CDATA[", lt)) {
      const end = input.indexOf("]]>", lt + 9);
      if (end === -1) return null;
      const cdata = input.slice(lt + 9, end);
      if (lastClosed !== null) lastClosed.tail += cdata;
      else if (stack.length > 0) stack[stack.length - 1].text += cdata;
      pos = end + 3;
      continue;
    }
    if (input.startsWith("<?", lt)) {
      const end = input.indexOf("?>", lt + 2);
      if (end === -1) return null;
      pos = end + 2;
      continue;
    }
    if (input.startsWith("<!", lt)) {
      // DOCTYPE or declaration
      const end = input.indexOf(">", lt + 2);
      if (end === -1) return null;
      pos = end + 1;
      continue;
    }
    // Find closing '>' respecting quoted attribute values.
    let gt = lt + 1;
    let quote: string | null = null;
    while (gt < len) {
      const ch = input[gt];
      if (quote) {
        if (ch === quote) quote = null;
      } else if (ch === '"' || ch === "'") {
        quote = ch;
      } else if (ch === ">") {
        break;
      }
      gt++;
    }
    if (gt >= len) return null;
    const inside = input.slice(lt + 1, gt);
    pos = gt + 1;

    if (inside.startsWith("/")) {
      const closeName = inside.slice(1).trim();
      if (!stack.length || stack[stack.length - 1].tag !== closeName) return null;
      lastClosed = stack.pop()!;
      continue;
    }

    const selfClosing = inside.endsWith("/");
    const body = selfClosing ? inside.slice(0, -1) : inside;
    const nameMatch = /^([A-Za-z_][\w:.-]*)/.exec(body);
    if (!nameMatch) return null;
    const tag = nameMatch[1];
    const attrs = parseAttrs(body.slice(tag.length));
    const el: XmlElement = {tag, attrs, text: "", tail: "", children: []};
    if (stack.length > 0) {
      stack[stack.length - 1].children.push(el);
    } else {
      if (root !== null) return null; // multiple top-level elements
      root = el;
    }
    if (selfClosing) {
      lastClosed = el;
    } else {
      stack.push(el);
      lastClosed = null;
    }
  }
  if (stack.length > 0) return null;
  return root;
}

const SECTION_DIVS = new Set(["DIV8", "DIV9"]);
const GROUP_DIVS = new Set(["DIV1", "DIV2", "DIV3", "DIV4", "DIV5", "DIV6", "DIV7"]);
const GROUP_KEYS: Record<string, string> = {
  TITLE: "title", SUBTITLE: "subtitle", CHAPTER: "chapter",
  SUBCHAP: "subchapter", PART: "part", SUBPART: "subpart", SUBJGRP: "subject_group",
};
const CONTAINERS = new Set(["EXTRACT", "SCOL2", "SCOL3", "DIV", "FTNT", "MATH", "GPH", "ECFR"]);
const TABLES = new Set(["TABLE", "GPOTABLE"]);
const PLURALS: Record<string, string> = {
  title: "titles", subtitle: "subtitles", chapter: "chapters",
  subchapter: "subchapters", part: "parts", subpart: "subparts",
  subject_group: "subject_groups", division: "divisions",
};
const ITALIC = new Set(["I", "E", "EM"]);
const FOOTNOTE_MARK = /^\s*(\d{1,3}|\*{1,3})\s*$/;
const WS_RE = /\s+/g;

const clean = (text: string) => text.replace(WS_RE, " ").trim();
const tagOf = (e: XmlElement) => e.tag.toUpperCase();
const getAttr = (e: XmlElement, name: string) => e.attrs[name] ?? e.attrs[name.toLowerCase()] ?? e.attrs[name.toUpperCase()];

function imageUrl(e: XmlElement): string {
  const src = (e.attrs.src ?? e.attrs.SRC ?? "").trim();
  if (src.startsWith("/")) return ECFR_SITE + src;
  return src || "(no source given)";
}

function* iterAll(e: XmlElement): Generator<XmlElement> {
  yield e;
  for (const child of e.children) yield* iterAll(child);
}

class Unit {
  element: XmlElement;
  heading = "";
  paragraphs: string[] = [];
  tables: Obj[] = [];
  notes: Obj[] = [];
  examples: Obj[] = [];
  images: string[] = [];
  citations: string[] = [];
  editorial_notes: string[] = [];
  pending_amendments: string[] = [];
  authority: string[] = [];
  source: string[] = [];
  unparsed_tables = 0;
  first_head: XmlElement | undefined;

  constructor(element: XmlElement) {
    this.element = element;
    this.first_head = element.children.find(c => tagOf(c) === "HEAD");
  }

  inline(e: XmlElement): string {
    const parts: string[] = [];
    this.inlineChildren(e, parts);
    return clean(parts.join(""));
  }

  private inlineChildren(e: XmlElement, parts: string[]): void {
    if (e.text) parts.push(e.text);
    const children = e.children;
    let index = 0;
    while (index < children.length) {
      const child = children[index];
      const childTag = tagOf(child);
      if (
        (childTag === "SUP" || childTag === "SU") &&
        ["\u2212", "-", "+"].includes(child.text.trim()) &&
        child.children.length === 0 &&
        !child.tail.trim() &&
        /[\u00d7x*]\s*10\s*$/.test(parts.join("")) &&
        index + 1 < children.length
      ) {
        const digits = children[index + 1];
        const digitsTag = tagOf(digits);
        if (
          (digitsTag === "SUP" || digitsTag === "SU") &&
          digits.children.length === 0 &&
          /^\d+$/.test(digits.text.trim())
        ) {
          parts.push("^" + child.text.trim() + digits.text.trim());
          if (digits.tail) parts.push(digits.tail);
          index += 2;
          continue;
        }
      }
      this.inlineElement(child, parts);
      if (child.tail) parts.push(child.tail);
      index++;
    }
  }

  private inlineElement(e: XmlElement, parts: string[]): void {
    const tag = tagOf(e);
    if (ITALIC.has(tag)) {
      const inner: string[] = [];
      this.inlineChildren(e, inner);
      const text = inner.join("");
      const core = text.trim();
      if (core) {
        const lead = text.slice(0, text.length - text.trimStart().length);
        const trail = text.slice(text.trimEnd().length);
        parts.push(`${lead}*${core}*${trail}`);
      } else {
        parts.push(text);
      }
    } else if (tag === "SUP" || tag === "SU") {
      const inner: string[] = [];
      this.inlineChildren(e, inner);
      const text = inner.join("");
      const mark = FOOTNOTE_MARK.exec(text);
      parts.push(mark ? ` [fn ${mark[1]}] ` : text);
    } else if (tag === "FTREF") {
      parts.push(" [fn] ");
    } else if (tag === "BR") {
      parts.push(" ");
    } else if (tag === "IMG") {
      const url = imageUrl(e);
      this.images.push(url);
      parts.push(` [Image: ${url}] `);
    } else if (tag === "FR") {
      const inner: string[] = [];
      this.inlineChildren(e, inner);
      if (parts.length && /\d$/.test(parts[parts.length - 1])) parts.push(" ");
      parts.push(inner.join(""));
    } else {
      this.inlineChildren(e, parts);
    }
  }

  blocks(e: XmlElement, out: string[], onDiv?: (child: XmlElement) => void): void {
    if (e.text && e.text.trim()) out.push(clean(e.text));
    for (const child of e.children) {
      this.block(child, out, onDiv);
      if (child.tail && child.tail.trim()) out.push(clean(child.tail));
    }
  }

  private block(e: XmlElement, out: string[], onDiv?: (child: XmlElement) => void): void {
    const tag = tagOf(e);
    if (!tag) return;
    if (SECTION_DIVS.has(tag) || GROUP_DIVS.has(tag)) {
      if (onDiv) onDiv(e);
      else this.blocks(e, out, onDiv);
    } else if (tag === "HEAD" && e === this.first_head) {
      this.heading = this.inline(e);
    } else if (tag === "CITA") {
      this.add(this.citations, this.inline(e));
    } else if (tag === "XREF") {
      this.add(this.pending_amendments, this.inline(e));
    } else if (tag === "EDNOTE") {
      this.add(this.editorial_notes, this.joined(e));
    } else if (tag === "AUTH") {
      this.add(this.authority, this.joined(e));
    } else if (tag === "SOURCE") {
      this.add(this.source, this.joined(e));
    } else if (tag === "NOTE") {
      this.labeled(e, out, this.notes, "note");
    } else if (tag === "EXAMPLE") {
      this.labeled(e, out, this.examples, "example");
    } else if (TABLES.has(tag)) {
      this.table(e, out);
    } else if (tag === "IMG") {
      const url = imageUrl(e);
      this.images.push(url);
      out.push(`[Image: ${url}]`);
    } else if (tag === "STARS") {
      out.push("* * * * *");
    } else if (CONTAINERS.has(tag)) {
      this.blocks(e, out, onDiv);
    } else {
      this.add(out, this.inline(e));
    }
  }

  private add(target: string[], text: string): void {
    if (text) target.push(text);
  }

  private joined(e: XmlElement): string {
    const pieces: string[] = [];
    this.blocks(e, pieces);
    return clean(pieces.join(" "));
  }

  private labeled(e: XmlElement, out: string[], target: Obj[], kind: string): void {
    const number = target.length + 1;
    const entry: Obj = {[kind]: number};
    target.push(entry);
    let label = "";
    const body: string[] = [];
    if (e.text && e.text.trim()) body.push(clean(e.text));
    for (const child of e.children) {
      if (!label && !body.length && tagOf(child) === "HED") {
        label = this.inline(child);
      } else {
        this.block(child, body);
      }
      if (child.tail && child.tail.trim()) body.push(clean(child.tail));
    }
    if (label) entry.label = label;
    entry.paragraphs = body;
    out.push(label ? `[See ${kind} ${number}: ${label}]` : `[See ${kind} ${number}]`);
  }

  private table(e: XmlElement, out: string[]): void {
    const caption: string[] = [];
    const headnotes: string[] = [];
    const rows: string[][] = [];
    const notes: string[] = [];
    for (const node of iterAll(e)) {
      const tag = tagOf(node);
      if (tag === "CAPTION") {
        for (const p of node.children) {
          const text = this.inline(p);
          if (!text) continue;
          if ((getAttr(p, "class") ?? "").toLowerCase() === "headnote") headnotes.push(text);
          else caption.push(text);
        }
        if (node.text && node.text.trim()) caption.unshift(clean(node.text));
      } else if (tag === "TTITLE") {
        this.add(caption, this.inline(node));
      } else if (tag === "TR" || tag === "ROW" || tag === "BOXHD") {
        const cellTags = tag === "BOXHD" ? ["CHED"] : ["TD", "TH", "ENT"];
        const cells = node.children.filter(c => cellTags.includes(tagOf(c))).map(c => this.inline(c));
        if (cells.some(Boolean)) rows.push(cells);
      } else if (tag === "TNOTE" || tag === "TDESC") {
        this.add(notes, this.inline(node));
      }
    }
    if (!rows.length) {
      if (this.inline(e)) this.unparsed_tables += 1;
      return;
    }
    const number = this.tables.length + 1;
    const table: Obj = {table: number};
    if (caption.length) table.caption = caption.join(" ");
    if (headnotes.length) table.headnote = headnotes.join(" ");
    table.rows = rows;
    if (notes.length) table.notes = notes;
    this.tables.push(table);
    out.push(caption.length ? `[See table ${number}: ${table.caption}]` : `[See table ${number}]`);
  }

  render(): void {
    this.blocks(this.element, this.paragraphs);
  }

  asDict(always: string[] = []): Obj {
    const result: Obj = {};
    const fields: [string, unknown][] = [
      ["heading", this.heading],
      ["paragraphs", this.paragraphs],
      ["citations", this.citations],
      ["tables", this.tables],
      ["notes", this.notes],
      ["examples", this.examples],
      ["images", this.images],
      ["pending_amendments", this.pending_amendments],
      ["editorial_notes", this.editorial_notes],
    ];
    for (const [key, value] of fields) {
      const nonEmpty = Array.isArray(value) ? value.length > 0 : Boolean(value);
      if (nonEmpty || always.includes(key)) result[key] = value;
    }
    if (this.authority.length) result.authority = this.authority.join(" ");
    if (this.source.length) result.source = this.source.join(" ");
    return result;
  }
}

function extractMetadata(e: XmlElement, date: string | null): Obj | null {
  const raw = e.attrs.hierarchy_metadata;
  if (!raw) return null;
  let meta: unknown = null;
  for (const candidate of [raw, unescapeHtml(raw)]) {
    try {
      meta = JSON.parse(candidate);
      break;
    } catch {
      continue;
    }
  }
  if (!meta || typeof meta !== "object" || Array.isArray(meta)) return null;
  const out = {...(meta as Obj)};
  if (typeof out.path === "string" && out.path.includes("_SUBSTITUTE_DATE_")) {
    out.path = out.path.replaceAll("/on/_SUBSTITUTE_DATE_/", date ? `/on/${date}/` : "/current/");
  }
  if (typeof out.path === "string" && out.path.startsWith("/")) {
    out.url = ECFR_SITE + out.path;
  }
  return out;
}

function parseRoot(text: string): XmlElement | null {
  const body = text.replace(DECL_RE, "");
  for (const attempt of [text, `<ECFR>${body}</ECFR>`]) {
    const root = parseXmlTree(attempt);
    if (!root) continue;
    const tag = tagOf(root);
    if (SECTION_DIVS.has(tag) || GROUP_DIVS.has(tag) || tag === "ECFR") return root;
    return {tag: "ECFR", attrs: {}, text: "", tail: "", children: [root]};
  }
  return null;
}

function fallback(text: string): Obj {
  const pieces = text.replace(DECL_RE, "").split(/<[^>]+>/).map(p => clean(unescapeHtml(p))).filter(Boolean);
  return {
    heading: "",
    paragraphs: pieces,
    citations: [],
    warning: "eCFR sent text this server could not read as XML, so paragraphs, headings and tables may be run together or split oddly. Use raw_xml=True to see exactly what eCFR sent.",
  };
}

function unitWarnings(units: Unit[]): string[] {
  const out: string[] = [];
  const pending = units.filter(u => u.pending_amendments.length > 0);
  if (pending.length) {
    if (units.length === 1) {
      out.push("eCFR links an amendment to this text that was published in the Federal Register and may not be in effect yet (see pending_amendments). Check that document before relying on this text.");
    } else {
      const names = pending.slice(0, 10).map(u => u.element.attrs.N || "?").join(", ");
      const more = pending.length > 10 ? ` and ${pending.length - 10} more` : "";
      out.push(`${pending.length} section(s) have a published amendment that may not be in effect yet (${names}${more}; see each section's pending_amendments).`);
    }
  }
  const images = units.reduce((sum, u) => sum + u.images.length, 0);
  if (images) {
    out.push(`This text includes ${images} image(s), such as formulas, forms or figures, that can't be shown as text; each is marked [Image: <link>] where it appears.`);
  }
  const unparsed = units.reduce((sum, u) => sum + u.unparsed_tables, 0);
  if (unparsed) {
    out.push(`${unparsed} table(s) contained content that could not be parsed into rows and were omitted. Use raw_xml=True to inspect.`);
  }
  return out;
}

function parseContainer(root: XmlElement): {result: Obj; units: Unit[]} {
  const units: Unit[] = [];
  const sections: Obj[] = [];
  const groups = new Map<string, Obj[]>();

  const visit = (div: XmlElement, context: Record<string, string>, unit: Unit) => {
    const onDiv = (child: XmlElement) => {
      const ctag = tagOf(child);
      if (SECTION_DIVS.has(ctag)) {
        const section = new Unit(child);
        section.render();
        units.push(section);
        const key = ctag === "DIV9" ? "appendix" : "section";
        sections.push({[key]: child.attrs.N || "", ...context, ...section.asDict(["heading", "paragraphs"])});
        return;
      }
      const group = new Unit(child);
      units.push(group);
      const kind = GROUP_KEYS[(child.attrs.TYPE || "").toUpperCase()] ?? "division";
      const record: Obj = kind === "subject_group" ? {...context} : {[kind]: child.attrs.N || "", ...context};
      if (!groups.has(kind)) groups.set(kind, []);
      groups.get(kind)!.push(record);
      const inner = {...context};
      const label = group.first_head ? group.inline(group.first_head) : "";
      inner[kind] = kind === "subject_group" ? label : (child.attrs.N || "");
      visit(child, inner, group);
      Object.assign(record, group.asDict(["heading"]));
    };
    unit.blocks(div, unit.paragraphs, onDiv);
  };

  const top = new Unit(root);
  units.push(top);
  visit(root, {}, top);
  const result = top.asDict(["heading"]);
  for (const [kind, records] of groups) result[PLURALS[kind]] = records;
  result.section_count = sections.length;
  result.sections = sections;
  return {result, units};
}

/** Parse eCFR XML into clean text matching _xml_text.parse(). */
export function parseXmlToText(xmlContent: string | null | undefined, date: string | null = null): Obj {
  if (!xmlContent || !xmlContent.trim()) {
    return {heading: "", paragraphs: [], citations: []};
  }
  const root = parseRoot(xmlContent);
  if (!root) return fallback(xmlContent);

  let hasChildSections = false;
  for (const node of iterAll(root)) {
    if (node !== root && SECTION_DIVS.has(tagOf(node))) {
      hasChildSections = true;
      break;
    }
  }
  const meta = extractMetadata(root, date);
  let result: Obj;
  let warns: string[];
  if (!hasChildSections) {
    const unit = new Unit(root);
    unit.render();
    result = unit.asDict(["heading", "paragraphs", "citations"]);
    warns = unitWarnings([unit]);
  } else {
    const parsed = parseContainer(root);
    result = parsed.result;
    warns = unitWarnings(parsed.units);
  }
  if (meta) result.hierarchy_metadata = [meta];
  if (result.tables?.length || (result.sections ?? []).some((s: Obj) => s.tables?.length)) {
    result.table_note = TABLE_NOTE;
  }
  if (warns.length) result.warning = warns.join(" ");
  return result;
}
