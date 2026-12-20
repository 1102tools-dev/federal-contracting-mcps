// A small HTML tree builder that reads pages the way the Python package does:
// Python's html.parser tokenizer feeding BeautifulSoup's tree builder
// (bs4.builder._htmlparser, bs4 4.15). It is used only by the pass-through
// (src/live.ts), so its answers match the copy that scripts/load_acquisition_gov.py
// parses with BeautifulSoup. What matters for that, and is kept here:
// - no HTML5 tree construction: an end tag closes the nearest open tag of its
//   name (or nothing), void elements close at once, nothing closes implicitly;
// - adjacent text (including character references) is one string, and a
//   comment, doctype or processing instruction splits it;
// - text inside script, style, template, rt and rp is not "text" for
//   get_text() or the package's NavigableString checks; CDATA sections are;
// - whitespace-only strings collapse to "\n" or " " (outside pre/textarea);
// - class is a list of whitespace-separated names.

export type Kind = "text" | "cdata" | "other";

export class Text {
  parent: Element | null = null;
  data: string;
  kind: Kind;
  constructor(data: string, kind: Kind) {
    this.data = data;
    this.kind = kind;
  }
}

export class Element {
  parent: Element | null = null;
  children: Node[] = [];
  classes: string[];
  name: string;
  attrs: Record<string, string>;
  constructor(name: string, attrs: Record<string, string>) {
    this.name = name;
    this.attrs = attrs;
    this.classes = name === "[document]" ? [] : (attrs.class ?? "").split(/[\t\n\f\r ]+/).filter(Boolean);
  }

  get(name: string): string | undefined {
    return Object.hasOwn(this.attrs, name) ? this.attrs[name] : undefined;
  }

  /** Every node below this one, in document order. */
  *descendants(): Generator<Node> {
    const stack: Node[] = [...this.children].reverse();
    while (stack.length) {
      const node = stack.pop()!;
      yield node;
      if (node instanceof Element) for (let i = node.children.length - 1; i >= 0; i--) stack.push(node.children[i]);
    }
  }

  /** find_all(predicate) */
  findAll(test: (element: Element) => boolean): Element[] {
    const found: Element[] = [];
    for (const node of this.descendants()) if (node instanceof Element && test(node)) found.push(node);
    return found;
  }

  /** find(predicate): the first match, or null. */
  find(test: (element: Element) => boolean): Element | null {
    for (const node of this.descendants()) if (node instanceof Element && test(node)) return node;
    return null;
  }

  /** The NavigableString and CData strings below this element, in order. */
  *strings(): Generator<string> {
    for (const node of this.descendants()) if (node instanceof Text && node.kind !== "other") yield node.data;
  }

  /** get_text(separator, strip=strip) */
  getText(separator = "", strip = false): string {
    const parts: string[] = [];
    for (const text of this.strings()) {
      const value = strip ? pyStrip(text) : text;
      if (!strip || value) parts.push(value);
    }
    return parts.join(separator);
  }

  /** decompose(): remove this element (and everything in it) from the tree. */
  decompose(): void {
    if (!this.parent) return;
    const siblings = this.parent.children;
    siblings.splice(siblings.indexOf(this), 1);
    this.parent = null;
  }

  /** True when `ancestor` is this element or contains it. */
  within(ancestor: Element): boolean {
    for (let node: Element | null = this; node; node = node.parent) if (node === ancestor) return true;
    return false;
  }
}

export type Node = Element | Text;

const PY_WS = "\\t\\n\\v\\f\\r\\x1c-\\x20\\x85\\xa0\\u1680\\u2000-\\u200a\\u2028\\u2029\\u202f\\u205f\\u3000";
const PY_EDGES = new RegExp(`^[${PY_WS}]+|[${PY_WS}]+$`, "g");
const pyStrip = (text: string) => text.replace(PY_EDGES, "");

// HTMLTreeBuilder.empty_element_tags
const VOID = new Set(["area", "base", "br", "col", "embed", "hr", "img", "input", "keygen", "link", "menuitem", "meta",
  "param", "source", "track", "wbr", "basefont", "bgsound", "command", "frame", "image", "isindex", "nextid", "spacer"]);
// HTMLTreeBuilder.string_containers: strings inside these are not NavigableStrings.
const STRING_CONTAINERS = new Set(["rt", "rp", "style", "script", "template"]);
const PRESERVE_WHITESPACE = new Set(["pre", "textarea"]);
const CDATA_ELEMENTS = new Set(["script", "style"]);
const ASCII_SPACES = /^[\x20\x0a\x09\x0c\x0d]*$/;

// Windows-1252 for references 128-159, as UnicodeDammit.numeric_character_reference reads them.
const CP1252: Record<number, number> = {
  0x80: 0x20ac, 0x82: 0x201a, 0x83: 0x192, 0x84: 0x201e, 0x85: 0x2026, 0x86: 0x2020, 0x87: 0x2021, 0x88: 0x2c6, 0x89: 0x2030,
  0x8a: 0x160, 0x8b: 0x2039, 0x8c: 0x152, 0x8e: 0x17d, 0x91: 0x2018, 0x92: 0x2019, 0x93: 0x201c, 0x94: 0x201d, 0x95: 0x2022,
  0x96: 0x2013, 0x97: 0x2014, 0x98: 0x2dc, 0x99: 0x2122, 0x9a: 0x161, 0x9b: 0x203a, 0x9c: 0x153, 0x9e: 0x17e, 0x9f: 0x178,
};

function numericReference(code: number): string {
  if (code >= 0x80 && code <= 0x9f && CP1252[code]) return String.fromCodePoint(CP1252[code]);
  if (code === 0 || code > 0x10ffff || (code >= 0xd800 && code <= 0xdfff)) return "\ufffd";
  return String.fromCodePoint(code);
}

// HTML 4 named references plus the common HTML5 ones pages use.
const ENTITIES: Record<string, string> = {
  quot: '"', amp: "&", apos: "'", lt: "<", gt: ">", nbsp: "\xa0", iexcl: "¡", cent: "¢", pound: "£", curren: "¤", yen: "¥",
  brvbar: "¦", sect: "§", uml: "¨", copy: "©", ordf: "ª", laquo: "«", not: "¬", shy: "\xad", reg: "®", macr: "¯", deg: "°",
  plusmn: "±", sup2: "²", sup3: "³", acute: "´", micro: "µ", para: "¶", middot: "·", cedil: "¸", sup1: "¹", ordm: "º",
  raquo: "»", frac14: "¼", frac12: "½", frac34: "¾", iquest: "¿", Agrave: "À", Aacute: "Á", Acirc: "Â", Atilde: "Ã", Auml: "Ä",
  Aring: "Å", AElig: "Æ", Ccedil: "Ç", Egrave: "È", Eacute: "É", Ecirc: "Ê", Euml: "Ë", Igrave: "Ì", Iacute: "Í", Icirc: "Î",
  Iuml: "Ï", ETH: "Ð", Ntilde: "Ñ", Ograve: "Ò", Oacute: "Ó", Ocirc: "Ô", Otilde: "Õ", Ouml: "Ö", times: "×", Oslash: "Ø",
  Ugrave: "Ù", Uacute: "Ú", Ucirc: "Û", Uuml: "Ü", Yacute: "Ý", THORN: "Þ", szlig: "ß", agrave: "à", aacute: "á", acirc: "â",
  atilde: "ã", auml: "ä", aring: "å", aelig: "æ", ccedil: "ç", egrave: "è", eacute: "é", ecirc: "ê", euml: "ë", igrave: "ì",
  iacute: "í", icirc: "î", iuml: "ï", eth: "ð", ntilde: "ñ", ograve: "ò", oacute: "ó", ocirc: "ô", otilde: "õ", ouml: "ö",
  divide: "÷", oslash: "ø", ugrave: "ù", uacute: "ú", ucirc: "û", uuml: "ü", yacute: "ý", thorn: "þ", yuml: "ÿ", OElig: "Œ",
  oelig: "œ", Scaron: "Š", scaron: "š", Yuml: "Ÿ", fnof: "ƒ", circ: "ˆ", tilde: "˜", ensp: "\u2002", emsp: "\u2003",
  thinsp: "\u2009", zwnj: "\u200c", zwj: "\u200d", lrm: "\u200e", rlm: "\u200f", ndash: "–", mdash: "—", lsquo: "‘",
  rsquo: "’", sbquo: "‚", ldquo: "“", rdquo: "”", bdquo: "„", dagger: "†", Dagger: "‡", bull: "•", hellip: "…", permil: "‰",
  prime: "′", Prime: "″", lsaquo: "‹", rsaquo: "›", oline: "‾", frasl: "⁄", euro: "€", trade: "™", larr: "←", uarr: "↑",
  rarr: "→", darr: "↓", harr: "↔", minus: "−", le: "≤", ge: "≥", ne: "≠", infin: "∞", check: "✓", hyphen: "‐", dash: "‐",
  Alpha: "Α", Beta: "Β", Gamma: "Γ", Delta: "Δ", alpha: "α", beta: "β", gamma: "γ", delta: "δ", mu: "μ", pi: "π", sigma: "σ",
  loz: "◊", spades: "♠", clubs: "♣", hearts: "♥", diams: "♦", sim: "∼", asymp: "≈", equiv: "≡", sum: "∑", prod: "∏",
  radic: "√", part: "∂", forall: "∀", exist: "∃", empty: "∅", nabla: "∇", isin: "∈", notin: "∉", ni: "∋", lowast: "∗",
  prop: "∝", ang: "∠", and: "∧", or: "∨", cap: "∩", cup: "∪", int: "∫", there4: "∴", cong: "≅", sub: "⊂", sup: "⊃",
  nsub: "⊄", sube: "⊆", supe: "⊇", oplus: "⊕", otimes: "⊗", perp: "⊥", sdot: "⋅", lceil: "⌈", rceil: "⌉", lfloor: "⌊",
  rfloor: "⌋", lang: "〈", rang: "〉", crarr: "↵", lArr: "⇐", uArr: "⇑", rArr: "⇒", dArr: "⇓", hArr: "⇔", weierp: "℘",
  image: "ℑ", real: "ℜ", alefsym: "ℵ", NewLine: "\n", Tab: "\t", colon: ":", comma: ",", period: ".", excl: "!",
  quest: "?", num: "#", dollar: "$", percnt: "%", lpar: "(", rpar: ")", ast: "*", plus: "+", sol: "/", semi: ";",
  equals: "=", commat: "@", lsqb: "[", rsqb: "]", bsol: "\\", lowbar: "_", grave: "`", lcub: "{", rcub: "}", verbar: "|",
};

/** html.unescape for attribute values (named references with or without ';', numeric ones). */
function unescapeAttr(value: string): string {
  if (!value.includes("&")) return value;
  return value.replace(/&(#[0-9]+;?|#[xX][0-9a-fA-F]+;?|[a-zA-Z][a-zA-Z0-9]*;?)/g, (whole, ref: string) => {
    if (ref[0] === "#") {
      const hex = ref[1] === "x" || ref[1] === "X";
      const code = parseInt(ref.slice(hex ? 2 : 1).replace(";", ""), hex ? 16 : 10);
      return numericReference(code);
    }
    const name = ref.replace(";", "");
    return Object.hasOwn(ENTITIES, name) ? ENTITIES[name] : whole;
  });
}

const START_TAG_OPEN = /<[a-zA-Z]/y;
const TAG_NAME = /[a-zA-Z][^\t\n\r\f />\x00]*/y;
const ATTRIBUTE = /[\t\n\r\f /]*(?:([^\t\n\r\f />][^\t\n\r\f /=>]*)(?:[\t\n\r\f ]*=+[\t\n\r\f ]*('[^']*'|"[^"]*"|(?!['"])[^>\t\n\r\f ]*))?)?/y;
const CHARREF = /&#(?:([0-9]+)|[xX]([0-9a-fA-F]+));?/y;
const ENTITYREF = /&([a-zA-Z][-.a-zA-Z0-9]*);?/y;

/** BeautifulSoup(html, "html.parser"): the document root. */
export function parseHtml(html: string): Element {
  const root = new Element("[document]", {});
  const stack: Element[] = [root];
  const counts = new Map<string, number>();
  const alreadyClosed: string[] = [];
  let pending: string[] = [];
  let containerDepth = 0;
  let preserveDepth = 0;

  const current = () => stack[stack.length - 1];
  const append = (node: Node) => {
    node.parent = current();
    current().children.push(node);
  };
  const endData = () => {
    if (!pending.length) return;
    let data = pending.join("");
    pending = [];
    if (!preserveDepth && ASCII_SPACES.test(data)) data = data.includes("\n") ? "\n" : " ";
    append(new Text(data, containerDepth ? "other" : "text"));
  };
  const push = (element: Element) => {
    append(element);
    stack.push(element);
    counts.set(element.name, (counts.get(element.name) ?? 0) + 1);
    if (STRING_CONTAINERS.has(element.name)) containerDepth++;
    if (PRESERVE_WHITESPACE.has(element.name)) preserveDepth++;
  };
  const pop = () => {
    const element = stack.pop()!;
    counts.set(element.name, counts.get(element.name)! - 1);
    if (STRING_CONTAINERS.has(element.name)) containerDepth--;
    if (PRESERVE_WHITESPACE.has(element.name)) preserveDepth--;
  };
  // BeautifulSoup._popToTag: pop up to and including the nearest open tag of this name.
  const popTo = (name: string) => {
    endData();
    if (!counts.get(name)) return;
    while (stack.length > 1) {
      const top = current();
      pop();
      if (top.name === name) return;
    }
  };
  const endTag = (name: string, checkAlreadyClosed = true) => {
    const at = checkAlreadyClosed ? alreadyClosed.indexOf(name) : -1;
    if (at >= 0) alreadyClosed.splice(at, 1);
    else popTo(name);
  };
  const special = (node: Text) => {
    endData();
    append(node);
  };

  const n = html.length;
  let i = 0;
  let cdata: string | null = null;
  while (i < n) {
    if (cdata) {
      // Raw text up to the element's end tag.
      const close = new RegExp(`</${cdata}(?=[\\t\\n\\r\\f />])`, "ig");
      close.lastIndex = i;
      const found = close.exec(html);
      const j = found ? found.index : n;
      if (j > i) pending.push(html.slice(i, j));
      i = j;
      if (!found) break;
      const end = html.indexOf(">", j);
      cdata = null;
      endTag(found[0].slice(2).toLowerCase());
      i = end < 0 ? n : end + 1;
      continue;
    }
    let j = i;
    while (j < n && html[j] !== "<" && html[j] !== "&") j++;
    if (j > i) pending.push(html.slice(i, j));
    i = j;
    if (i >= n) break;
    if (html[i] === "&") {
      CHARREF.lastIndex = i;
      let m = CHARREF.exec(html);
      if (m) {
        pending.push(numericReference(m[1] !== undefined ? parseInt(m[1], 10) : parseInt(m[2], 16)));
        i = CHARREF.lastIndex;
        continue;
      }
      ENTITYREF.lastIndex = i;
      m = ENTITYREF.exec(html);
      if (m) {
        pending.push(Object.hasOwn(ENTITIES, m[1]) ? ENTITIES[m[1]] : `&${m[1]}`);
        i = ENTITYREF.lastIndex;
        continue;
      }
      pending.push("&");
      i++;
      continue;
    }
    // html[i] === "<"
    START_TAG_OPEN.lastIndex = i;
    if (START_TAG_OPEN.test(html)) {
      TAG_NAME.lastIndex = i + 1;
      const name = TAG_NAME.exec(html)![0].toLowerCase();
      let k = TAG_NAME.lastIndex;
      const attrs: Record<string, string> = {};
      // Attributes up to the closing '>' (quoted values may contain '>').
      while (k < n && html[k] !== ">") {
        if (html.startsWith("/>", k)) break;
        ATTRIBUTE.lastIndex = k;
        const a = ATTRIBUTE.exec(html);
        if (!a || ATTRIBUTE.lastIndex === k) {
          k++;
          continue;
        }
        k = ATTRIBUTE.lastIndex;
        if (a[1] !== undefined) {
          let value = a[2] ?? "";
          if ((value[0] === "'" && value.endsWith("'") && value.length > 1) || (value[0] === '"' && value.endsWith('"') && value.length > 1)) {
            value = value.slice(1, -1);
          }
          attrs[a[1].toLowerCase()] = a[2] === undefined ? "" : unescapeAttr(value);
        }
      }
      const selfClosing = html.startsWith("/>", k);
      i = k >= n ? n : k + (selfClosing ? 2 : 1);
      endData();
      const element = new Element(name, attrs);
      push(element);
      if (selfClosing) {
        endTag(name, false);
      } else if (VOID.has(name)) {
        endTag(name, false);
        alreadyClosed.push(name);
      } else if (CDATA_ELEMENTS.has(name)) {
        cdata = name;
      }
      continue;
    }
    if (html.startsWith("</", i)) {
      const end = html.indexOf(">", i + 2);
      if (end < 0) {
        pending.push(html.slice(i));
        break;
      }
      const m = /^[a-zA-Z][^\t\n\r\f />]*/.exec(html.slice(i + 2, end));
      if (m) endTag(m[0].toLowerCase());
      i = end + 1;
      continue;
    }
    if (html.startsWith("<!--", i)) {
      let end = html.indexOf("-->", i + 4);
      if (end < 0) end = n;
      special(new Text(html.slice(i + 4, end), "other"));
      i = Math.min(n, end + 3);
      continue;
    }
    if (html.startsWith("<![CDATA[", i)) {
      let end = html.indexOf("]]>", i + 9);
      if (end < 0) end = n;
      special(new Text(html.slice(i + 9, end), "cdata"));
      i = Math.min(n, end + 3);
      continue;
    }
    if (html.startsWith("<!", i) || html.startsWith("<?", i)) {
      let end = html.indexOf(">", i + 2);
      if (end < 0) end = n;
      special(new Text(html.slice(i + 2, end), "other"));
      i = Math.min(n, end + 1);
      continue;
    }
    pending.push("<");
    i++;
  }
  endData();
  return root;
}

/** _validate_html_body: size, tag count and nesting limits, with the package's messages. */
export function validateHtmlBody(bytes: number, html: string, maxBytes: number): void {
  if (bytes > maxBytes) throw new Error("HTML source exceeds the size limit.");
  let count = 0;
  for (const tag of html.matchAll(/<[^>]*>/g)) {
    count++;
    if (count > 75_000 || tag[0].length > 16_384) throw new Error("HTML source exceeds the parser complexity limit.");
  }
  // DepthGuard: open non-void tags, closed back to the nearest one of the same name.
  const open: string[] = [];
  for (const tag of html.matchAll(/<(\/?)([a-zA-Z][^\t\n\r\f />\x00]*)[^>]*?(\/?)>/g)) {
    const name = tag[2].toLowerCase();
    if (tag[1]) {
      const at = open.lastIndexOf(name);
      if (at >= 0) open.length = at;
    } else if (!tag[3] && !VOID.has(name)) {
      open.push(name);
      if (open.length > 128) throw new Error("HTML source exceeds the nesting limit.");
    }
  }
}
