// The pass-through: when the origin server is down, the Worker answers by
// reading acquisition.gov live instead of saying the data is unavailable.
// There is no Cloudflare copy (no D1, R2, KV or stored files). The five tools
// (src/tools.ts) run unchanged over `liveDatabase()`, a D1-shaped reader that
// fetches only the pages a call needs and parses them the way
// scripts/load_acquisition_gov.py parses them for the copy (the package's
// _html.py rules, ported with src/html.ts and src/dates.ts), so live answers
// have the copy's shape and text.
//
// Per call it fetches at most two pages, one at a time: the RFO index, one part
// page or one guidance page (and the index after a part page that is missing).
// The list tools need only the index. PDFs are not read here: the copy reads
// them with checks for words drawn as outlines and OCR for scanned pages, which
// a Worker can't do, so a PDF's answer says its text isn't available right now
// and links the official PDF. Fetches have a timeout, follow at most three
// redirects within acquisition.gov, are bounded in size, send a 1102tools user
// agent, and are kept briefly in Cloudflare's cache and this isolate's memory,
// so repeated questions don't each cost acquisition.gov a request.
//
// With a recent link index (src/link-index.ts) a call is first answered from it
// alone (`fromSavedIndex`): the RFO index, each page's source details and
// section titles, and PDF links, with nothing fetched. Only a call that needs a
// page's text falls through to the live read, which still takes the RFO index
// from the link index rather than acquisition.gov.
import SERVER from "../../../servers/acquisition-gov-mcp/server.json" with {type: "json"};
import {casefold} from "./casefold.ts";
import {labeledDate} from "./dates.ts";
import {Element, parseHtml, validateHtmlBody} from "./html.ts";
import {linkIndexFresh, type LinkIndex} from "./link-index.ts";
import {OVERRIDES, CURRENT_SQL, DOC_OF_SQL, PDF_ERROR_SQL, PDF_KEY_SQL, SOURCE_SQL, type Database, type Statement} from "./tools.ts";
import {cpLen, cpSlice, pySorted, splitlines, squash} from "./text.ts";

export type FetchFn = (input: string, init?: RequestInit) => Promise<Response>;

const BASE_URL = "https://www.acquisition.gov";
export const RFO_INDEX_URL = `${BASE_URL}/far-overhaul/far-part-deviation-guide`;
export const GUIDANCE_URLS: Record<string, string> = {
  faq: `${BASE_URL}/far-overhaul/faqs`,
  policy_and_guidance: `${BASE_URL}/far-overhaul/policy-and-guidance`,
  deviation_guidance: `${BASE_URL}/sites/default/files/page_file_uploads/FAR-Council-Deviation-Guidance-on-FAR-Overhaul.pdf`,
};
const ALLOWED_HOSTS = new Set(["acquisition.gov", "www.acquisition.gov"]);
const USER_AGENT = `acquisition-gov-mcp/${SERVER.version as string} (1102tools hosted pass-through; +https://github.com/1102tools-dev/federal-contracting-mcps)`;
const TIMEOUT_MS = 10_000;
const MAX_REDIRECTS = 3;
const MAX_HTML_BYTES = 5 * 1024 * 1024;
// Cloudflare's cache for acquisition.gov's answers: pages change at most a few times a day.
const EDGE_CACHE = {cacheEverything: true, cacheTtlByStatus: {"200-299": 1800, "404": 300, "410": 300, "500-599": 0}};
// Parsed pages kept in this isolate's memory.
const MEMO_MS = 5 * 60_000;
const MEMO_ENTRIES = 8;


/** A PDF's answer during the pass-through. */
export const pdfUnavailable = (url: string) =>
  `This document's text isn't available right now. Read the official PDF on Acquisition.gov: ${url}`;

// ---------- URLs (urllib.parse.urljoin and _html._validated_url) ----------

function splitUrl(url: string) {
  const m = /^(?:([a-zA-Z][a-zA-Z0-9+.-]*):)?(?:\/\/([^/?#]*))?([^?#]*)(?:\?([^#]*))?(?:#(.*))?$/s.exec(url)!;
  return {scheme: m[1]?.toLowerCase() ?? "", netloc: m[2] ?? null, path: m[3], query: m[4] ?? "", fragment: m[5] ?? ""};
}

function unsplit(scheme: string, netloc: string | null, path: string, query: string, fragment: string): string {
  let url = path;
  if (netloc !== null && netloc !== "" || scheme) {
    if (url && !url.startsWith("/")) url = "/" + url;
    url = "//" + (netloc ?? "") + url;
  }
  if (scheme) url = `${scheme}:${url}`;
  if (query) url += `?${query}`;
  if (fragment) url += `#${fragment}`;
  return url;
}

/** urllib.parse.urljoin(base, ref), without its encoding-free paths changing (no percent-encoding). */
export function urljoin(base: string, ref: string): string {
  ref = ref.replace(/^[\x00-\x20]+/, "").replace(/[\t\r\n]/g, "");
  if (!ref) return base;
  const b = splitUrl(base);
  const r = splitUrl(ref);
  if (r.scheme && r.scheme !== b.scheme) return ref;
  const scheme = b.scheme;
  if (r.netloc !== null) return unsplit(scheme, r.netloc, r.path, r.query, r.fragment);
  if (!r.path) return unsplit(scheme, b.netloc, b.path, r.query || b.query, r.fragment);
  const baseParts = b.path.split("/");
  if (baseParts.at(-1) !== "") baseParts.pop();
  let segments = r.path.startsWith("/") ? r.path.split("/") : [...baseParts, ...r.path.split("/")];
  if (segments.length > 2) segments = [segments[0], ...segments.slice(1, -1).filter(Boolean), segments.at(-1)!];
  const resolved: string[] = [];
  for (const segment of segments) {
    if (segment === "..") resolved.pop();
    else if (segment !== ".") resolved.push(segment);
  }
  if (segments.at(-1) === "." || segments.at(-1) === "..") resolved.push("");
  return unsplit(scheme, b.netloc, resolved.join("/") || "/", r.query, r.fragment);
}

/** _validated_url: an HTTPS acquisition.gov URL without credentials, port or fragment, or an Error. */
export function validatedUrl(url: string): string {
  const parts = splitUrl(url);
  if (parts.scheme !== "https") throw new Error("Only HTTPS Acquisition.gov URLs are permitted.");
  const netloc = parts.netloc ?? "";
  if (netloc.includes("@") || netloc.includes(":")) throw new Error("Credentials and explicit ports are not permitted in source URLs.");
  const host = netloc.toLowerCase().replace(/\.+$/, "");
  if (!ALLOWED_HOSTS.has(host)) throw new Error(`Host '${host}' is not on the Acquisition.gov allowlist.`);
  return unsplit("https", host, parts.path || "/", parts.query, "");
}

async function sha256(data: string | Uint8Array): Promise<string> {
  const bytes = typeof data === "string" ? new TextEncoder().encode(data) : data;
  const digest = await crypto.subtle.digest("SHA-256", bytes as Uint8Array<ArrayBuffer>);
  return [...new Uint8Array(digest)].map(b => b.toString(16).padStart(2, "0")).join("");
}

/** _source_id */
export const sourceId = async (kind: string, url: string) => `${kind}-${(await sha256(url)).slice(0, 20)}`;

/** server._now(): UTC, to the second. */
const nowIso = (now: Date) => now.toISOString().replace(/\.\d+Z$/, "+00:00");

// ---------- fetching ----------

type Fetched = {url: string; final_url: string; text: string; bytes: number; sha256: string; fetched_at: string}
  | {url: string; error: string; fetched_at: string};

async function readBounded(response: Response, limit: number): Promise<Uint8Array | null> {
  const declared = Number(response.headers.get("Content-Length") ?? "0");
  if (declared > limit) {
    await response.body?.cancel();
    return null;
  }
  if (!response.body) return new Uint8Array();
  const reader = response.body.getReader();
  const chunks: Uint8Array[] = [];
  let size = 0;
  for (;;) {
    const {done, value} = await reader.read();
    if (done) break;
    size += value.byteLength;
    if (size > limit) {
      await reader.cancel();
      return null;
    }
    chunks.push(value);
  }
  const out = new Uint8Array(size);
  let at = 0;
  for (const chunk of chunks) {
    out.set(chunk, at);
    at += chunk.byteLength;
  }
  return out;
}

/** One HTML page, as the loader's fetch reports it: the body, or the error text the copy would store. */
async function fetchHtml(fetchFn: FetchFn, url: string, now: Date): Promise<Fetched> {
  const fetched_at = nowIso(now);
  let current: string;
  try {
    current = validatedUrl(url);
  } catch (error) {
    return {url, error: (error as Error).message, fetched_at};
  }
  for (let redirect = 0; redirect <= MAX_REDIRECTS; redirect++) {
    let response: Response;
    try {
      response = await fetchFn(current, {
        method: "GET", redirect: "manual", signal: AbortSignal.timeout(TIMEOUT_MS),
        headers: {"User-Agent": USER_AGENT, Accept: "text/html,application/pdf"},
        cf: EDGE_CACHE,
      } as RequestInit);
    } catch (error) {
      const name = (error as Error)?.name;
      return {url, error: name === "TimeoutError" || name === "AbortError"
        ? "Network error calling Acquisition.gov: the request timed out."
        : "Network error calling Acquisition.gov: could not connect.", fetched_at};
    }
    if ([301, 302, 303, 307, 308].includes(response.status)) {
      await response.body?.cancel();
      const location = response.headers.get("Location");
      if (!location || redirect >= MAX_REDIRECTS) return {url, error: "Acquisition.gov exceeded the redirect limit or omitted Location.", fetched_at};
      try {
        current = validatedUrl(urljoin(current, location));
      } catch (error) {
        return {url, error: (error as Error).message, fetched_at};
      }
      continue;
    }
    if (response.status < 200 || response.status >= 300) {
      await response.body?.cancel();
      return {url, error: `Acquisition.gov returned HTTP ${response.status}.`, fetched_at};
    }
    const type = (response.headers.get("Content-Type") ?? "").split(";")[0].trim().toLowerCase();
    if (type !== "text/html") {
      await response.body?.cancel();
      return {url, error: `Unexpected Content-Type '${type}' from Acquisition.gov.`, fetched_at};
    }
    let body: Uint8Array | null;
    try {
      body = await readBounded(response, MAX_HTML_BYTES);
    } catch {
      return {url, error: "Network error calling Acquisition.gov: the answer was cut off.", fetched_at};
    }
    if (body === null) return {url, error: "HTML source exceeds the size limit.", fetched_at};
    return {url, final_url: current, text: new TextDecoder("utf-8").decode(body), bytes: body.byteLength, sha256: await sha256(body), fetched_at};
  }
  return {url, error: "Acquisition.gov exceeded the redirect limit.", fetched_at};
}

// ---------- parsing (the loader's parse_index and parse_html) ----------

const PART_RE = /(?:FAR\s*)?Part\s*[-:]?\s*([0-9]{1,2})/i;
const HEADING = /^h[1-6]$/;
const GUIDANCE_IDENTITY = /(?<![\p{L}\p{N}_])(?:far\s+overhaul|rfo|frequently\s+asked|faqs?|policy|guidance)(?![\p{L}\p{N}_])/iu;
const isHeading = (e: Element) => HEADING.test(e.name);
const hasClass = (e: Element, name: string) => e.classes.includes(name) || (e.attrs.class ?? null) === name;
const titleText = (e: Element) => squash(e.getText(" ", true));

/** A parsed source: the docs row's info and the rows the loader writes for it. */
export interface Parsed {
  kind: string;
  info: Record<string, unknown>;
  streams?: Record<string, string>;
  headings?: [number, string, number, number][];
  parts?: Record<string, any>[];
}

/** _main_content */
function mainContent(root: Element): Element {
  const content = root.find(e => e.name === "main") ?? root.find(e => e.name === "article")
    ?? root.find(e => hasClass(e, "region-content")) ?? root;
  const unwanted = new Set(["script", "style", "nav", "header", "footer", "form"]);
  const prune = content.findAll(e => unwanted.has(e.name) || e.classes.includes("block-agov-favorites") || e.get("id") === "system-breadcrumb");
  for (const element of prune) if (element.parent) element.decompose();
  return content;
}

/** _text_lines */
const textLines = (node: Element) => splitlines(node.getText("\n")).filter(line => squash(line)).map(squash);

/** section_spans: every heading's section as a span of one stream of text lines (offsets in code points). */
function sectionSpans(node: Element): [string, [number, string, number, number][]] {
  const headings = node.findAll(isHeading);
  const position = new Map(headings.map((h, i) => [h, i]));
  const lines: string[] = [];
  const spans = headings.map(() => [0, 0]);
  let open: [number, number][] = [];
  for (const element of node.descendants()) {
    if (element instanceof Element) {
      if (!isHeading(element)) continue;
      const level = Number(element.name[1]);
      open = open.filter(([i, openLevel]) => {
        if (level > openLevel) return true;
        spans[i][1] = lines.length;
        return false;
      });
      const i = position.get(element);
      if (i !== undefined) {
        spans[i][0] = lines.length;
        open.push([i, level]);
      }
    } else if (element.kind !== "other") {
      const text = squash(element.data);
      if (text) lines.push(text);
    }
  }
  for (const [i] of open) spans[i][1] = lines.length;
  const offsets = [0];
  for (const line of lines) offsets.push(offsets.at(-1)! + cpLen(line) + 1);
  const rows = headings.map((h, i): [number, string, number, number] => {
    const [first, last] = spans[i];
    const start = offsets[first];
    return [i, casefold(titleText(h)), start, last > first ? offsets[last] - 1 : start];
  });
  return [lines.join("\n"), rows];
}

/** parse_html: a part or guidance page as _parse_html_document reads it, plus every heading's section. */
export function parseHtmlPage(html: string, bytes: number, part: number | null, resource: string | null): Parsed {
  let node: Element;
  try {
    validateHtmlBody(bytes, html, MAX_HTML_BYTES);
    node = mainContent(parseHtml(html));
    if (part !== null) {
      const hidden = ["visual-hidden", "hidden", "usa-sr-only"];
      const visible = node.findAll(e => e.name === "h1" && !hidden.some(c => e.classes.includes(c)));
      if (visible.some(h => Number(PART_RE.exec(h.getText(" ", true))?.[1] ?? -1) === part)) {
        const hiddenTitles = node.findAll(e => (e.name === "h1" && e.classes.includes("visual-hidden")) || (e.name === "h2" && e.classes.includes("hidden")));
        for (const h of hiddenTitles) if (Number(PART_RE.exec(h.getText(" ", true))?.[1] ?? -1) === part) h.decompose();
      }
      const title = node.find(e => e.name === "h1") ?? node.find(e => e.name === "h2");
      const titlePart = title ? PART_RE.exec(title.getText(" ", true)) : null;
      if (titlePart === null || Number(titlePart[1]) !== part) {
        return {kind: "html", info: {error: `The returned HTML could not be verified as FAR Overhaul Part ${part}.`}};
      }
    } else if (resource === "faq" || resource === "policy_and_guidance") {
      if (!node.findAll(e => e.name === "h1" || e.name === "h2").some(h => GUIDANCE_IDENTITY.test(h.getText(" ", true)))) {
        return {kind: "html", info: {error: `The returned HTML could not be verified as Acquisition.gov RFO ${resource} guidance.`}};
      }
    }
  } catch (error) {
    return {kind: "html", info: {error: error instanceof Error && /^HTML source exceeds/.test(error.message) ? error.message : "HTML parsing failed."}};
  }
  const text = textLines(node).join("\n");
  const textError = text ? null : "The official HTML source contains no extractable content.";
  const window = cpSlice(text, 0, 8192);
  const dates = textError ? {issuance_date: null, updated_date: null} : {
    issuance_date: labeledDate(window, "Issuance") ?? labeledDate(window, "Issued") ?? labeledDate(window, "Published"),
    updated_date: labeledDate(window, "Update") ?? labeledDate(window, "Updated"),
  };
  const [sections, headings] = sectionSpans(node);
  return {kind: "html", info: {...dates, text_error: textError}, streams: {text, sections}, headings};
}

const LINK_OVERRIDES = new Map(OVERRIDES.links.map(o => [`${o.part} ${o.posted}`, o]));

/** _rewrite_host: a posted link on a known wrong Acquisition.gov host (a staging site), moved to the real one. */
function rewriteHost(url: string): string {
  const parts = splitUrl(url);
  const host = (OVERRIDES.host_rewrites as Record<string, string>)[(parts.netloc ?? "").toLowerCase()];
  return host ? unsplit(parts.scheme, host, parts.path, parts.query, parts.fragment) : url;
}

/** _part_from_card */
function partFromCard(card: Element): number | null {
  const title = card.find(e => hasClass(e, "far-title")) ?? card.find(isHeading);
  const m = PART_RE.exec(title ? title.getText(" ", true) : card.getText(" ", true));
  return m ? Number(m[1]) : null;
}

/** _agency_name */
function agencyName(link: Element): string {
  const title = squash(link.get("title") ?? "");
  const visible = link.getText(" ", true);
  const generic = /^(?:download|view|open)?\s*(?:pdf|document|file)?$/i.test(title);
  const raw = generic && squash(visible) ? visible : title || visible;
  const text = squash(raw).replace(/\s+(?:class\s+)?deviation.*$/i, "");
  return text.replace(/^[ :-]+|[ :-]+$/g, "") || "Unspecified agency";
}

/** _parse_index (raises with the package's messages). */
async function parseIndexCards(html: string, bytes: number, sourceUrl: string): Promise<Record<string, any>[]> {
  validateHtmlBody(bytes, html, MAX_HTML_BYTES);
  const root = parseHtml(html);
  let cards = root.findAll(e => e.classes.includes("content-card") && e.classes.includes("far-card"));
  if (!cards.length) cards = root.findAll(e => e.classes.includes("far-card"));
  const results: Record<string, any>[] = [];
  for (const [i, card] of cards.entries()) {
    const part = partFromCard(card);
    if (part === null || part < 1 || part > 53) throw new Error("The Acquisition.gov index contains an unrecognized FAR part card.");
    const farTitle = card.find(e => hasClass(e, "far-title"));
    const titleNode = (farTitle && farTitle.find(e => e.name === "a")) ?? card.find(e => e.name === "a");
    const href = titleNode?.get("href");
    const partUrl = href ? validatedUrl(urljoin(sourceUrl, href)) : `${RFO_INDEX_URL}/far-overhaul-part-${part}`;
    const title = titleNode ? titleText(titleNode) : `FAR Part ${part}`;
    const cardText = squash(card.getText(" ", true));
    const issuance = labeledDate(cardText, "Issuance") ?? labeledDate(cardText, "Issued") ?? labeledDate(cardText, "Published");
    const updated = labeledDate(cardText, "Update") ?? labeledDate(cardText, "Updated");
    const deviations: Record<string, any>[] = [];
    const warnings: string[] = [];
    const skipped: string[] = [];
    const details = card.find(e => e.name === "details" && e.classes.includes("agency-deviations"))
      ?? card.find(e => e.classes.includes("agency-deviations"));
    const links = details ? details.findAll(e => e.name === "a") : [];
    for (const [j, link] of links.entries()) {
      const linkHref = link.get("href");
      if (!linkHref) continue;
      let url: string;
      try {
        url = validatedUrl(rewriteHost(urljoin(sourceUrl, linkHref)));
      } catch {
        warnings.push("An agency-deviation link was skipped because it is outside permitted HTTPS Acquisition.gov sources; the deviation count excludes that link.");
        skipped.push(agencyName(link));
        continue;
      }
      const fix = LINK_OVERRIDES.get(`${part} ${url}`);
      if (fix) url = fix.url;
      deviations.push({
        source_id: await sourceId("agency-deviation", url),
        source_kind: "agency_class_deviation",
        agency: agencyName(link),
        far_parts: [part],
        source_url: url,
        index_occurrence: j + 1,
        issuance_date: null,
        updated_date: null,
        effective_date: (OVERRIDES.effective_dates as Record<string, string>)[url] ?? null,
        expiration_date: null,
        applicability_text: null,
        retrieved_at: null,
        content_sha256: null,
        text_extraction_status: "not_retrieved",
        warnings: ["Dates and applicability require retrieval of the official document.", ...(fix ? [fix.note] : [])],
      });
    }
    results.push({
      source_id: await sourceId("model-part", partUrl),
      source_kind: "model_deviation",
      part,
      title,
      source_url: partUrl,
      issuance_date: issuance,
      updated_date: updated,
      agency_deviations: deviations,
      index_ordinal: i + 1,
      warnings,
      // Who posted each skipped link, so agency-filtered lists warn only when it's theirs.
      ...(skipped.length ? {skipped_link_agencies: skipped} : {}),
    });
  }
  if (results.length && !results.some(r => r.agency_deviations.length) && !results.some(r => r.warnings.length)) {
    throw new Error("The Acquisition.gov index contains FAR part cards but no agency deviations; the page structure may have changed.");
  }
  return results;
}

const INDEX_UNRECOGNIZED = "The Acquisition.gov index structure was not recognized; no results can be confirmed.";

/** agency_table: posted labels with the matcher's normalized form and acronym. */
function agencyTable(parts: Record<string, any>[]): [string, string, string | null][] {
  const names = pySorted(new Set(parts.flatMap(p => p.agency_deviations.map((d: any) => d.agency as string))));
  const normalize = (text: string) => casefold(text).replace(/[^a-z0-9]+/g, " ").trim();
  const acronym = (name: string) => {
    const m = /(?:\(([A-Za-z][A-Za-z0-9]{1,9})\)|(?:^|\s)((?:Do[A-Z]|[A-Z][A-Z0-9]{1,9})))$/u.exec(name);
    if (!m) return null;
    const token = m[1] ?? m[2];
    return [...token].filter(ch => ch !== ch.toLowerCase() && ch === ch.toUpperCase()).length >= 2 ? token.toUpperCase() : null;
  };
  return names.map(name => [name, normalize(name), acronym(name)]);
}

/** parse_index: the index's cards and deviations, or an info error the tools report plainly. */
export async function parseIndexPage(html: string, bytes: number, finalUrl: string): Promise<Parsed> {
  let parts: Record<string, any>[];
  try {
    parts = await parseIndexCards(html, bytes, finalUrl);
  } catch {
    return {kind: "index", info: {error: INDEX_UNRECOGNIZED}};
  }
  if (!parts.length) return {kind: "index", info: {error: INDEX_UNRECOGNIZED}};
  return {kind: "index", info: {parts: parts.length, agencies: agencyTable(parts)}, parts};
}

// ---------- sources and their rows ----------

type Row = Record<string, any>;
interface Source {
  final_url: string | null;
  source_id: string | null;
  retrieved_at: string | null;
  content_sha256: string | null;
  error: string | null;
  doc: string | null;
  info: string | null;
}
interface Loaded {source: Source; rows: Record<string, Row[]>}

const TABLES = ["chunks", "headings", "pages", "index_parts", "index_deviations"];

/** The rows doc_statements writes for one parsed document. */
function rowsOf(doc: string, parsed: Parsed): Record<string, Row[]> {
  const rows: Record<string, Row[]> = Object.fromEntries(TABLES.map(t => [t, []]));
  for (const [stream, text] of Object.entries(parsed.streams ?? {})) {
    rows.chunks.push({doc, stream, seq: 0, start: 0, length: cpLen(text), body: text});
  }
  for (const [idx, key, start, end] of parsed.headings ?? []) rows.headings.push({doc, idx, key, start, end});
  let seq = 0;
  for (const [ordinal, item] of (parsed.parts ?? []).entries()) {
    const {agency_deviations: deviations, ...card} = item;
    rows.index_parts.push({doc, ordinal, part: item.part, updated_date: item.updated_date, deviations: deviations.length, item: JSON.stringify(card)});
    for (const deviation of deviations) {
      rows.index_deviations.push({doc, seq: seq++, part: item.part, agency: deviation.agency, source_id: deviation.source_id,
        url: deviation.source_url, item: JSON.stringify(deviation)});
    }
  }
  return rows;
}

const errorSource = (fetched: {error: string; fetched_at: string}): Loaded =>
  ({source: {final_url: null, source_id: null, retrieved_at: fetched.fetched_at, content_sha256: null, error: fetched.error, doc: null, info: null}, rows: {}});

export interface LiveOptions {
  fetch?: FetchFn;
  now?: () => Date;
  /** The stored link index, if any (src/link-index.ts readLinkIndex); used only while fresh. */
  savedIndex?: () => Promise<LinkIndex | null>;
}

/** Raised by an index-only read that needs a page's text: the call is read live instead. */
export class IndexMiss extends Error {
  override name = "IndexMiss";
}

/** A source as the link index holds it, with the rows the tools read for it (no text). */
function savedSource(index: LinkIndex, key: string): Loaded | null {
  const s = index.sources[key];
  if (!s) return null;
  const doc = s.error ? null : `saved:${index.snapshot}:${key}`;
  const rows: Record<string, Row[]> = Object.fromEntries(TABLES.map(t => [t, []]));
  if (doc && key === "index") {
    for (const r of index.index_parts) rows.index_parts.push({doc, ...r, item: JSON.stringify(r.item)});
    for (const r of index.index_deviations) rows.index_deviations.push({doc, ...r, item: JSON.stringify(r.item)});
  }
  if (doc) for (const [idx, [hkey, start, end]] of (s.headings ?? []).entries()) rows.headings.push({doc, idx, key: hkey, start, end});
  return {
    source: {final_url: s.final_url, source_id: s.source_id, retrieved_at: s.retrieved_at, content_sha256: s.content_sha256,
      error: s.error, doc, info: s.info === null ? null : JSON.stringify(s.info)},
    rows,
  };
}

// Parsed pages shared by the calls this isolate answers. Only finished results
// are kept: a Worker must not await another request's fetch.
const memo = new Map<string, {at: number; value: Loaded}>();

/** One fetched-and-parsed HTML source, shared while fresh; failures are not kept. */
async function loadHtml(key: string, url: string, kind: string | null, parse: (f: Extract<Fetched, {text: string}>) => Promise<Parsed>, options: LiveOptions): Promise<Loaded> {
  const now = options.now?.() ?? new Date();
  const kept = memo.get(url);
  if (kept && now.getTime() - kept.at < MEMO_MS) return kept.value;
  const fetched = await fetchHtml(options.fetch ?? ((input, init) => globalThis.fetch(input, init)), url, now);
  if ("error" in fetched) return errorSource(fetched);
  const parsed = await parse(fetched);
  const doc = `live:${key}:${fetched.sha256.slice(0, 16)}`;
  const value: Loaded = {
    source: {final_url: fetched.final_url, source_id: kind ? await sourceId(kind, fetched.final_url) : null, retrieved_at: fetched.fetched_at,
      content_sha256: fetched.sha256, error: null, doc, info: JSON.stringify(parsed.info)},
    rows: rowsOf(doc, parsed),
  };
  memo.delete(url);
  memo.set(url, {at: now.getTime(), value});
  while (memo.size > MEMO_ENTRIES) memo.delete(memo.keys().next().value!);
  return value;
}

/** A PDF the pass-through does not read: its link and a plain note, nothing fetched. */
async function pdfSource(key: string, url: string, kind: string | null, guidance: boolean): Promise<Loaded> {
  const doc = `live:${key}`;
  const note = pdfUnavailable(url);
  const info = guidance
    ? {status: "not_retrieved", warnings: [note], fields: {issuance_date: null, effective_date: null, expiration_date: null, applicability_text: null}, total_pages: null}
    : {failure: ["", "not_retrieved", [note], {}, null, null]};
  const parsed: Parsed = guidance ? {kind: "guidance_pdf", info, streams: {text: "", lines: ""}} : {kind: "pdf", info};
  return {
    source: {final_url: url, source_id: kind ? await sourceId(kind, url) : null, retrieved_at: null, content_sha256: null, error: null, doc, info: JSON.stringify(info)},
    rows: rowsOf(doc, parsed),
  };
}

/** The sources and rows one tool call reads, fetched on first use. */
class LiveStore {
  private sources = new Map<string, Promise<Source | null>>();
  readonly tables: Record<string, Row[]> = Object.fromEntries(TABLES.map(t => [t, []]));
  // Guidance PDF headings: the pass-through has no text to search, so any heading "starts" at 0.
  readonly unread = new Set<string>();
  // Pages read from the link index: their text is not there (reading it raises IndexMiss).
  readonly textless = new Set<string>();

  private options: LiveOptions;
  private saved: () => Promise<LinkIndex | null>;
  private indexOnly: boolean;
  /** indexOnly: answer from the link index alone, never fetching. */
  constructor(options: LiveOptions, saved: () => Promise<LinkIndex | null> = async () => null, indexOnly = false) {
    this.options = options;
    this.saved = saved;
    this.indexOnly = indexOnly;
  }

  source(key: string): Promise<Source | null> {
    let found = this.sources.get(key);
    if (!found) {
      found = this.load(key).then(loaded => {
        if (!loaded) return null;
        for (const [table, rows] of Object.entries(loaded.rows)) this.tables[table].push(...rows);
        return loaded.source;
      });
      this.sources.set(key, found);
    }
    return found;
  }

  private async load(key: string): Promise<Loaded | null> {
    const part = /^part:([0-9]{1,2})$/.exec(key);
    const page = part !== null || key === "guidance:faq" || key === "guidance:policy_and_guidance";
    if (key === "index" || (page && this.indexOnly)) {
      const index = await this.saved();
      const loaded = index ? savedSource(index, key) : null;
      if (loaded) {
        if (loaded.source.doc && key !== "index") this.textless.add(loaded.source.doc);
        return loaded;
      }
      if (this.indexOnly) throw new IndexMiss(key);
    }
    if (key === "index") {
      return loadHtml(key, RFO_INDEX_URL, null, f => parseIndexPage(f.text, f.bytes, f.final_url), this.options);
    }
    if (part) {
      const n = Number(part[1]);
      return loadHtml(key, `${RFO_INDEX_URL}/far-overhaul-part-${n}`, "model-part", async f => parseHtmlPage(f.text, f.bytes, n, null), this.options);
    }
    if (key === "guidance:faq" || key === "guidance:policy_and_guidance") {
      const resource = key.slice("guidance:".length);
      return loadHtml(key, GUIDANCE_URLS[resource], "guidance", async f => parseHtmlPage(f.text, f.bytes, null, resource), this.options);
    }
    if (key === "guidance:deviation_guidance") {
      const loaded = await pdfSource(key, GUIDANCE_URLS.deviation_guidance, "guidance", true);
      this.unread.add(loaded.source.doc!);
      return loaded;
    }
    if (key.startsWith("pdf:")) return pdfSource(key, key.slice(4), null, false);
    return null;
  }

  async docOf(key: unknown): Promise<string | null> {
    return typeof key === "string" ? (await this.source(key))?.doc ?? null : null;
  }

  /** PDF_KEY: 'pdf:' || the first indexed URL of a deviation source id, or null. */
  async pdfKey(indexKey: unknown, id: unknown): Promise<string | null> {
    const doc = await this.docOf(indexKey);
    const row = this.tables.index_deviations.filter(r => r.doc === doc && r.source_id === id).sort((a, b) => a.seq - b.seq)[0];
    return row ? `pdf:${row.url}` : null;
  }
}

// ---------- the D1-shaped reader ----------
//
// tools.ts reads through a handful of SELECTs over the schema's tables. Here
// the subqueries that name a source (DOC_OF, PDF_KEY) are resolved first,
// fetching the source; what is left is one table with ANDed conditions, an
// order and a limit, evaluated over the rows of the sources fetched so far.
// Anything else is refused, so a new query shape fails a test rather than
// answering wrongly.

const PDF_DOC_SQL = `(SELECT doc FROM sources WHERE snapshot = ${CURRENT_SQL} AND key = ${PDF_KEY_SQL})`;
const SELECT = /^SELECT (DISTINCT )?(.+?) FROM (\w+) WHERE (.+?)(?: ORDER BY ([\w, ]+?))?(?: LIMIT (\?|\d+))?$/s;

async function resolve(store: LiveStore, sql: string, values: unknown[]): Promise<{sql: string; values: unknown[]}> {
  let out = "";
  const bound: unknown[] = [];
  let next = 0;
  for (let i = 0; i < sql.length;) {
    if (sql.startsWith(PDF_DOC_SQL, i)) {
      const key = await store.pdfKey(values[next++], values[next++]);
      bound.push(key === null ? null : await store.docOf(key));
      out += "?";
      i += PDF_DOC_SQL.length;
    } else if (sql.startsWith(PDF_KEY_SQL, i)) {
      bound.push(await store.pdfKey(values[next++], values[next++]));
      out += "?";
      i += PDF_KEY_SQL.length;
    } else if (sql.startsWith(DOC_OF_SQL, i)) {
      bound.push(await store.docOf(values[next++]));
      out += "?";
      i += DOC_OF_SQL.length;
    } else {
      if (sql[i] === "?") bound.push(values[next++]);
      out += sql[i++];
    }
  }
  return {sql: out, values: bound};
}

type Condition = (row: Row) => boolean;

function conditions(where: string, values: unknown[]): Condition[] {
  let next = 0;
  return where.split(" AND ").map((clause): Condition => {
    let m: RegExpExecArray | null;
    if ((m = /^(\w+) IN \(([?, ]+)\)$/.exec(clause))) {
      const column = m[1];
      const set = new Set(m[2].split(",").map(() => values[next++]));
      return row => set.has(row[column]);
    }
    if ((m = /^instr\((\w+), \?\) > 0$/.exec(clause))) {
      const column = m[1];
      const needle = values[next++];
      return row => typeof needle === "string" && String(row[column]).includes(needle);
    }
    if ((m = /^(\w+)( \+ (\w+))? (=|!=|<|<=|>|>=) \?$/.exec(clause))) {
      const [, a, , b, op] = m;
      const value = values[next++] as any;
      const of = (row: Row) => (b ? row[a] + row[b] : row[a]);
      // SQL: a comparison with NULL is never true.
      if (value === null || value === undefined) return () => false;
      switch (op) {
        case "=": return row => of(row) === value;
        case "!=": return row => of(row) !== value;
        case "<": return row => of(row) < value;
        case "<=": return row => of(row) <= value;
        case ">": return row => of(row) > value;
        default: return row => of(row) >= value;
      }
    }
    throw new Error(`pass-through: unsupported condition ${clause.slice(0, 60)}`);
  });
}

async function run(store: LiveStore, rawSql: string, rawValues: unknown[]): Promise<Row[]> {
  // Stored PDF fetch errors: the pass-through has none (it doesn't fetch the PDFs it lists).
  rawSql = rawSql.replace(PDF_ERROR_SQL, "pdf_error");
  if (rawSql.startsWith(SOURCE_SQL)) {
    const rest = rawSql.slice(SOURCE_SQL.length);
    if (rest === "'index'") return [await store.source("index")].filter(Boolean) as Row[];
    const {sql, values} = await resolve(store, rest, rawValues);
    if (sql !== "?") throw new Error("pass-through: unsupported source query");
    return typeof values[0] === "string" ? [await store.source(values[0])].filter(Boolean) as Row[] : [];
  }
  const {sql, values} = await resolve(store, rawSql, rawValues);
  const m = SELECT.exec(sql);
  if (!m || !Object.hasOwn(store.tables, m[3])) throw new Error(`pass-through: unsupported query ${sql.slice(0, 60)}`);
  const [, distinct, columns, table, where, order, limit] = m;
  const limitValue = limit === undefined ? null : limit === "?" ? Number(values.at(-1)) : Number(limit);
  const tests = conditions(where, limit === "?" ? values.slice(0, -1) : values);
  // A page read from the link index has no text: read the call live instead.
  if (table === "chunks" && store.textless.has(values[0] as string)) throw new IndexMiss("text");
  // Guidance PDF headings the pass-through can't read: every heading is "at" the start.
  if (table === "headings" && /^start$/.test(columns)) {
    const doc = values[0];
    if (store.unread.has(doc as string)) return [{start: 0}];
  }
  let rows = store.tables[table].filter(row => tests.every(t => t(row)));
  if (order) {
    const keys = order.split(",").map(k => k.trim().split(" "));
    rows = rows.sort((x, y) => {
      for (const [column, direction] of keys) {
        const d = x[column] < y[column] ? -1 : x[column] > y[column] ? 1 : 0;
        if (d) return direction === "DESC" ? -d : d;
      }
      return 0;
    });
  }
  let out = rows.map(row => {
    const picked: Row = {};
    for (const column of columns.split(", ")) {
      const sum = /^(\w+) \+ (\w+) AS (\w+)$/.exec(column);
      if (sum) picked[sum[3]] = row[sum[1]] + row[sum[2]];
      else if (/^\w+$/.test(column)) picked[column] = row[column];
      else throw new Error(`pass-through: unsupported column ${column}`);
    }
    return picked;
  });
  if (distinct) {
    const seen = new Set<string>();
    out = out.filter(row => {
      const key = JSON.stringify(row);
      if (seen.has(key)) return false;
      seen.add(key);
      return true;
    });
  }
  return limitValue === null ? out : out.slice(0, limitValue);
}

class LiveStatement implements Statement {
  private store: LiveStore;
  private sql: string;
  private values: unknown[];
  constructor(store: LiveStore, sql: string, values: unknown[] = []) {
    this.store = store;
    this.sql = sql;
    this.values = values;
  }
  bind(...values: unknown[]): Statement {
    return new LiveStatement(this.store, this.sql, values);
  }
  async all<T = Row>(): Promise<{results: T[]}> {
    return {results: await run(this.store, this.sql, this.values) as T[]};
  }
}

function storeDatabase(store: LiveStore): Database {
  return {
    prepare: (sql: string) => new LiveStatement(store, sql),
    // One at a time, in order: a call never fans out in parallel.
    async batch<T = Row>(statements: Statement[]) {
      const results: {results: T[]}[] = [];
      for (const statement of statements) results.push(await statement.all<T>());
      return results;
    },
  };
}

/** What rpc.ts's callTool asks a pass-through session for first: a database over
 * the link index alone and the index's as-of date, or null without a fresh index. */
export type FromSavedIndex = () => Promise<{db: Database; asOf: string} | null>;

/** A D1-shaped database that reads acquisition.gov live; each session (tool call) fetches afresh. */
export function liveDatabase(options: LiveOptions = {}) {
  const session = (): Database & {withSession(): Database; fromSavedIndex: FromSavedIndex} => {
    let saved: Promise<LinkIndex | null> | undefined;
    const fresh = () => saved ??= (async () => {
      let index: LinkIndex | null = null;
      try {
        index = (await options.savedIndex?.()) ?? null;
      } catch {
        index = null;
      }
      return index && linkIndexFresh(index, options.now?.() ?? new Date()) ? index : null;
    })();
    const store = new LiveStore(options, fresh);
    return {
      ...storeDatabase(store),
      withSession: () => session(),
      async fromSavedIndex() {
        const index = await fresh();
        return index ? {db: storeDatabase(new LiveStore(options, fresh, true)), asOf: index.as_of} : null;
      },
    };
  };
  return session();
}

/** Forget pages kept in memory (tests). */
export function clearLiveMemo(): void {
  memo.clear();
}

