// Shared helper for reading gzipped SAM.gov notice attachment bundles from R2.
// Objects live at `notices/<lowercase_notice_id>.json.gz` in bucket `1102tools-sam-attachments`.

export interface AttachmentsBucketObject {
  body: ReadableStream<any> | null;
}

export interface AttachmentsBucket {
  get(key: string): Promise<AttachmentsBucketObject | null>;
}

export interface RawAttachmentFile {
  filename: string;
  sha256?: string;
  status?: string;
  chars?: number;
  pdf_pages?: number;
  scanned_pages?: number;
  text?: string;
  /** Extractor version that read the file (absent before version 2, 2026-12-21). */
  extractor_version?: number;
  /** Set once the attachments job has corrected the stored text (its TEXT_REV). */
  text_rev?: number;
  /** The newest reader tried on the file, when its text stayed that of an older one: it is not waiting to be read again. */
  reread_tried?: number;
}

export interface RawAttachmentBundle {
  notice_id: string;
  solicitation_number?: string | null;
  notice_type?: string | null;
  naics?: string | null;
  posted_date?: string | null;
  extracted_at?: string | null;
  total_links?: number;
  files?: RawAttachmentFile[];
  skipped?: unknown[];
}

export interface AttachmentManifestItem {
  index: number;
  filename: string;
  chars: number;
  pdf_pages: number;
  scanned_pages: number;
  status: string;
  /** What this file's text cannot show (attachmentTextNotes); left out when there is nothing to say. */
  notes?: string[];
}

export interface AttachmentManifest {
  available: true;
  notice_id: string;
  solicitation_number: string | null;
  extracted_at: string | null;
  total_files: number;
  total_links: number;
  files: AttachmentManifestItem[];
  skipped: unknown[];
}

export interface AttachmentFileSlice {
  index: number;
  filename: string;
  status: string;
  pdf_pages: number;
  scanned_pages: number;
  chars: number;
  total_chars: number;
  offset: number;
  returned_chars: number;
  has_more: boolean;
  next_offset: number | null;
  notes?: string[];
  text: string;
}

export interface AttachmentAllFilesPayload {
  available: true;
  notice_id: string;
  solicitation_number: string | null;
  extracted_at: string | null;
  total_files: number;
  total_links: number;
  truncated: boolean;
  max_total_chars: number;
  files: Array<AttachmentManifestItem & {text: string; truncated: boolean}>;
  skipped: unknown[];
}

export const DEFAULT_MCP_ATTACHMENT_MAX_CHARS = 12_000;
export const MAX_MCP_ATTACHMENT_MAX_CHARS = 50_000;
export const MAX_EXPLORER_SINGLE_FILE_CHARS = 500_000;
export const MAX_EXPLORER_ALL_FILES_CHARS = 2_000_000;

// Short-lived bounded in-isolate LRU cache for parsed R2 attachment bundles.
// Eliminates repeat R2 GET + gunzip + JSON.parse across sequential MCP chunk reads
// and multi-file Explorer clicks within the same Worker isolate.
const BUNDLE_MEM_CACHE_MAX = 12;
const BUNDLE_MEM_CACHE_TTL_MS = 60_000;
const BUNDLE_MISS_TTL_MS = 30_000;
const BUNDLE_MEM_CACHE_MAX_BYTES = 16 * 1024 * 1024;

interface BundleCacheEntry {
  bundle: RawAttachmentBundle | null;
  bytes: number;
  expiresAt: number;
}

const bundleMemCache = new Map<string, BundleCacheEntry>();
let bundleMemCacheBytes = 0;
const cleanedTextCache = new WeakMap<RawAttachmentBundle, Map<number, CleanedFile>>();

function hasEdgeRuntime(): boolean {
  return Boolean((globalThis as {caches?: {default?: unknown}}).caches?.default);
}

/** Clears the in-isolate attachment bundle LRU cache (used by tests). */
export function clearAttachmentBundleCache(): void {
  bundleMemCache.clear();
  bundleMemCacheBytes = 0;
}

function getCachedBundle(key: string): {hit: true; bundle: RawAttachmentBundle | null} | {hit: false} {
  const entry = bundleMemCache.get(key);
  if (!entry) return {hit: false};
  if (entry.expiresAt <= Date.now()) {
    bundleMemCache.delete(key);
    bundleMemCacheBytes = Math.max(0, bundleMemCacheBytes - entry.bytes);
    return {hit: false};
  }
  // Refresh LRU recency
  bundleMemCache.delete(key);
  bundleMemCache.set(key, entry);
  return {hit: true, bundle: entry.bundle};
}

function setCachedBundle(key: string, bundle: RawAttachmentBundle | null, bytes: number): void {
  if (bytes > BUNDLE_MEM_CACHE_MAX_BYTES) return;
  const now = Date.now();
  const existing = bundleMemCache.get(key);
  if (existing) {
    bundleMemCache.delete(key);
    bundleMemCacheBytes = Math.max(0, bundleMemCacheBytes - existing.bytes);
  }
  // Sweep expired entries first
  for (const [k, v] of bundleMemCache) {
    if (v.expiresAt <= now) {
      bundleMemCache.delete(k);
      bundleMemCacheBytes = Math.max(0, bundleMemCacheBytes - v.bytes);
    }
  }
  while (
    bundleMemCache.size >= BUNDLE_MEM_CACHE_MAX ||
    (bundleMemCacheBytes + bytes > BUNDLE_MEM_CACHE_MAX_BYTES && bundleMemCache.size > 0)
  ) {
    const oldestKey = bundleMemCache.keys().next().value;
    if (oldestKey === undefined) break;
    const oldest = bundleMemCache.get(oldestKey);
    bundleMemCache.delete(oldestKey);
    if (oldest) bundleMemCacheBytes = Math.max(0, bundleMemCacheBytes - oldest.bytes);
  }
  const ttl = bundle ? BUNDLE_MEM_CACHE_TTL_MS : BUNDLE_MISS_TTL_MS;
  bundleMemCache.set(key, {bundle, bytes, expiresAt: now + ttl});
  bundleMemCacheBytes += bytes;
}

type CleanedFile = CleanedAttachmentText & {notes: string[]};

function getCleanedFile(bundle: RawAttachmentBundle, index: number, raw: string | undefined | null): CleanedFile {
  let perBundle = cleanedTextCache.get(bundle);
  if (!perBundle) {
    perBundle = new Map<number, CleanedFile>();
    cleanedTextCache.set(bundle, perBundle);
  }
  const cached = perBundle.get(index);
  if (cached !== undefined) return cached;
  const text = cleanAttachmentTextDetailed(raw);
  const cleaned = {...text, notes: attachmentTextNotes(bundle.files![index], text.text)};
  perBundle.set(index, cleaned);
  return cleaned;
}

function getCleanedFileText(bundle: RawAttachmentBundle, index: number, raw: string | undefined | null): string {
  return getCleanedFile(bundle, index, raw).text;
}

export interface CleanedAttachmentText {
  text: string;
  /** Pages (or the whole text, when it has no page markers) whose stored text was glyph codes. */
  unreadable_pages: number;
  /** `--- Page N ---` markers in the text: pages that have text, or a marker for removed glyph codes. */
  page_markers: number;
}

/** Shown in place of a page whose stored text was glyph codes; the attachments job stores it for such pages too. */
export const UNREADABLE_PAGE_TEXT = "[Unreadable text removed: this page's font has no character map, so its text did not extract. Open the original on SAM.gov.]";

/** At the head of every page of a fully scanned file, from the attachments job (IMAGE_PAGE_TEXT). */
export const IMAGE_PAGE_TEXT = "[This page was read from an image. Check figures against the original file.]";
const IMAGE_PAGE = /^---\s*Page\s+\d+\s*---[ \t]*\n\[This page was read from an image\. Check figures against the original file\.\]$/m;

/** Shown in place of a page whose stored text is only a viewer's "open this in Adobe Reader" message. */
export const VIEWER_PLACEHOLDER_PAGE_TEXT = "[This page only tells viewers to open the file in Adobe Reader (a dynamic form or PDF portfolio), so its content did not extract. Open the original on SAM.gov.]";

// What a viewer that cannot open a dynamic (XFA) form or a PDF portfolio shows on the page (December 2026:
// 197 cached XFA forms such as DD 254s, CDRLs and Q&As and ~110 portfolios holding RFQs, CDRLs and drawings
// were "ok" with only this message). Matches the attachments job (is_viewer_placeholder).
const VIEWER_PLACEHOLDER = /If\s+this\s+message\s+is\s+not\s+eventually\s+replaced\s+by\s+the\s+proper\s+contents\s+of\s+the\s+document|open\s+this\s+PDF\s+portfolio\s+in|To\s+view\s+the\s+full\s+contents\s+of\s+this\s+document,\s+you\s+need\s+a\s+later\s+version\s+of\s+the\s+PDF\s+viewer/i;

/** True when a page's text is only the "open this in Adobe Reader" message of an XFA form or PDF portfolio. */
export function isViewerPlaceholder(text: string): boolean {
  const t = text.trim();
  return t.length > 0 && t.length < 2000 && VIEWER_PLACEHOLDER.test(t);
}

const PAGE_MARKER_SPLIT = /^(---\s*Page\s+\d+\s*---)[ \t]*$/m;
const PAGE_MARKER_COUNT = /^---\s*Page\s+\d+\s*---[ \t]*$/gm;
// Whitespace, form fill (underscores, dot leaders, rules, bullets) and box drawing: left out of the count.
const NOT_COUNTED = /[\s_.\-\u2013\u2014=*|\u2022\u00b7\u2500-\u257f]/gu;
const SUSPECT = /[\u0000-\u0008\u000e-\u001f\u007f-\u009f\p{Cn}\p{Co}\ufffd]/u;
const CONTROL = /[\p{Cc}\p{Cn}\ufffd]/gu;
const PRIVATE_USE = /\p{Co}/gu;
const CONTROL_CODE = /[\u0001-\u0008\u000e-\u001f\u007f-\u009f]/g;
const SYMBOL_FONT = /[\uf020-\uf07e]/g;
const ANY_SYMBOL_FONT = /[\uf020-\uf07e]/;

/** Text set in a symbol-encoded font comes out as U+F020-U+F07E (U+F000 + ASCII); when most of a page is
 *  in that range, shift it back to ASCII. Matches the attachments job (fix_symbol_font_text). */
export function fixSymbolFontText(text: string): string {
  if (!ANY_SYMBOL_FONT.test(text)) return text;
  const sym = text.match(SYMBOL_FONT)?.length ?? 0;
  const n = text.replace(/\s/gu, "").length;
  if (!n || sym / n < 0.5) return text;
  return text.replace(SYMBOL_FONT, ch => String.fromCharCode(ch.charCodeAt(0) - 0xf000));
}

/** True when text is glyph codes from a font with no character map rather than words (December 2026:
 *  509 cached wage determinations and forms held ~45,000 characters of \x01\x02\x03... marked "ok").
 *  Judged by control and private-use characters, which readable text and OCR output never carry in
 *  bulk. Matches the attachments job (is_unreadable_text with codes_only). */
export function isUnreadableText(text: string): boolean {
  if (!SUSPECT.test(text)) return false;
  const counted = text.replace(NOT_COUNTED, "");
  const n = counted.length;
  if (n < 20) return false;
  const ctrl = counted.match(CONTROL)?.length ?? 0;
  const pua = counted.match(PRIVATE_USE)?.length ?? 0;
  return ctrl / n >= 0.04 || pua / n >= 0.3;
}

// Some fonts store each letter a fixed number of character codes down: "5HPRYH DQG VDOYDJH" is "Remove and salvage"
// 29 down, and a second family is 28 down. No other shift was found in 27,000 stored PDFs (December 2026).
const LETTER_SHIFTS = [28, 29];
const COMMON_WORDS = new Set(("the and for with that this from any not are will shall have been must which other all has may was " +
  "were its their such under each page date name number contract contractor section type system price item description " +
  "quantity unit total government project work office service services agency requirements required drawing notes").split(" "));
const shiftDown = (word: string, by: number) => String.fromCharCode(...[...word].map(ch => ch.charCodeAt(0) - by));
const SHIFTED_WORDS = LETTER_SHIFTS.map(by => new Map([...COMMON_WORDS].flatMap(word =>
  [word, word[0].toUpperCase() + word.slice(1), word.toUpperCase()].map(w => [shiftDown(w, by), word] as const))));
// "the", "and" or "for" shifted: a coded page of text has one and few other pages do, so most files stop here.
const SHIFTED_HINT = /WKH|DQG|IRU|7KH|\$QG|\)RU|7\+\(|\$1'|\)25|XLI|ERH|JSV|8LI|%RH|\*SV|8,\)|%2\(|\*36/;

/** True when most common words on a page appear only after shifting its letters back. Drawings, part lists and
 *  equipment tables have few words either way, so they stay. */
function isShiftedText(text: string): boolean {
  if (!SHIFTED_HINT.test(text)) return false;
  const words = text.split(/[\s\u0001-\u001f]+/);
  const plain = words.filter(w => COMMON_WORDS.has(w.replace(/[.,;:()]/g, "").toLowerCase())).length;
  return SHIFTED_WORDS.some(shifted => {
    const found = words.flatMap(w => shifted.get(w) ?? []);
    return found.length > plain && new Set(found).size >= 3;
  });
}

/** True when a page's letters stand for other letters: shifted text, or words that are mostly no words (no vowel, or
 *  five consonants in a row) on a page that also has control characters, which drawings and tables do not. */
export function isCodedText(text: string): boolean {
  if (isShiftedText(text)) return true;
  const control = text.match(CONTROL_CODE)?.length ?? 0;
  if (!control || control < 0.01 * text.replace(/\s/g, "").length) return false;
  const words = text.match(/[A-Za-z\u00c0-\u024f]{4,}/g) ?? [];
  const good = words.filter(w => !/^[b-df-hj-np-tv-xz]+$/i.test(w) && !/[b-df-hj-np-tv-xz]{5}/i.test(w)).length;
  return words.length >= 20 && good < 0.75 * words.length;
}

// The commonest pairs of letters in English words: half of a word's pairs are among them, and few of a coded word's.
const COMMON_PAIRS = new Set(("on er ti in nt re at te en io or co es ed al ra it de ct ce me st ac ic th ng an ro se tr le pr ar ri ta ve li ec is ns ma si em ll nc pe pa ca ha fi " +
  "ur di na ne ss su el to he il la vi nd qu as ch om ni ea po ge rt wi hi fo ov et ts ie ci pl ai rm da ir ou un us ol lo ui ia ag id cl rs sh mi fe iv").split(" "));
const LETTERS_ONLY = /^[A-Za-z]+$/;
const looksLikeWord = (w: string) => LETTERS_ONLY.test(w) && !/^[b-df-hj-np-tv-xz]+$/i.test(w) && !/[b-df-hj-np-tv-xz]{5}/i.test(w);

function isOrdinaryWord(word: string): boolean {
  if (!looksLikeWord(word)) return false;
  const low = word.toLowerCase();
  let common = 0;
  for (let i = 0; i < low.length - 1; i++) if (COMMON_PAIRS.has(low.slice(i, i + 2))) common++;
  return 2 * common >= low.length - 1;
}

/** True when a page reads as words although it has many control characters: a code where each space should be, or a
 *  coded footer on a readable page. Such a page is shown. Matches the attachments job (is_mostly_words). */
export function isMostlyWords(text: string): boolean {
  const n = text.replace(/\s/g, "").length;
  const control = text.match(CONTROL_CODE)?.length ?? 0;
  if (2 * control > n || (text.match(PRIVATE_USE)?.length ?? 0) >= 0.3 * n) return false;
  const words = text.match(/[A-Za-z\u00c0-\u024f]{4,}/g) ?? [];
  if (words.length < 8 || words.filter(looksLikeWord).length < 0.3 * words.length) return false;
  const pieces = text.split(/[\s\u0001-\u001f]+/);
  if (SHIFTED_WORDS.some(shifted => 20 * pieces.filter(w => shifted.has(w)).length > words.length)) return false;
  return words.filter(isOrdinaryWord).join("").length >= 0.25 * (n - control);
}

const isRemovedPage = (text: string) => text.trimStart().startsWith(UNREADABLE_PAGE_TEXT);

const withoutCarriage = (raw: string) => raw.replace(/\u0000/g, "").replace(/\r\n?/g, "\n").replace(/[\uf0a7\uf0b7\uf076]/g, "•");
const trimLines = (text: string) => text.replace(/[ \t]+\n/g, "\n").replace(/\n{3,}/g, "\n\n").trim();

/** Cleans extracted text and replaces pages of glyph codes with a marker; a file whose every page is
 *  glyph codes comes back empty, so it is labeled no_text_extracted. */
export function cleanAttachmentTextDetailed(raw: string | undefined | null): CleanedAttachmentText {
  if (!raw) return {text: "", unreadable_pages: 0, page_markers: 0};
  const base = withoutCarriage(raw);
  // Most files have no control, private-use or unassigned characters: nothing to judge page by page.
  const parts = SUSPECT.test(base) || SHIFTED_HINT.test(base) || VIEWER_PLACEHOLDER.test(base) || base.includes(UNREADABLE_PAGE_TEXT) ? base.split(PAGE_MARKER_SPLIT) : [base];
  let unreadable = 0;
  let readable = 0;
  if (parts.length === 1) {
    let fixed = fixSymbolFontText(parts[0]);
    const coded = isUnreadableText(fixed) || isCodedText(fixed);
    const words = coded && isMostlyWords(fixed);
    if (words) fixed = fixed.replace(CONTROL_CODE, " ");
    if (isRemovedPage(fixed) || (coded && !words) || isViewerPlaceholder(fixed)) return {text: "", unreadable_pages: 1, page_markers: 0};
    parts[0] = fixed;
  } else {
    // parts: [before first marker, marker, page text, marker, page text, ...]
    for (let i = 2; i < parts.length; i += 2) {
      let fixed = fixSymbolFontText(parts[i]);
      const coded = isUnreadableText(fixed) || isCodedText(fixed);
      const words = coded && isMostlyWords(fixed);
      if (words) fixed = fixed.replace(CONTROL_CODE, " ");
      if (isRemovedPage(fixed)) {
        unreadable++;
      } else if (coded && !words) {
        unreadable++;
        parts[i] = `\n${UNREADABLE_PAGE_TEXT}\n\n`;
      } else if (isViewerPlaceholder(fixed)) {
        unreadable++;
        parts[i] = `\n${VIEWER_PLACEHOLDER_PAGE_TEXT}\n\n`;
      } else {
        if (fixed.trim()) readable++;
        parts[i] = fixed;
      }
    }
    if (unreadable && !readable && !parts[0].trim()) return {text: "", unreadable_pages: unreadable, page_markers: 0};
  }
  const text = trimLines(parts.join(""));
  return {text, unreadable_pages: unreadable, page_markers: text.match(PAGE_MARKER_COUNT)?.length ?? 0};
}

/** Pages of a PDF with no text that OCR never tried. The extractor OCRs every page with (almost) no text
 *  and counts it in scanned_pages, so a blank page is always among them; before December 21, 2026 it
 *  OCRed only pages that listed an image and dropped the rest (a 110-page solicitation kept 2 pages, "ok"). */
export function pagesNeverRead(file: Pick<RawAttachmentFile, "pdf_pages" | "scanned_pages" | "extractor_version">, cleaned: CleanedAttachmentText): number {
  const pages = typeof file.pdf_pages === "number" ? file.pdf_pages : 0;
  if (!pages || !cleaned.page_markers) return 0;
  const scanned = typeof file.scanned_pages === "number" ? file.scanned_pages : 0;
  const withoutText = pages - cleaned.page_markers;
  if (withoutText > scanned) return withoutText - scanned;
  // From extractor version 2 on, pages whose OCR did not finish are named in the text and the status says
  // partial; the rest without text are blank pages OCR read as empty. Flagging those marked complete files
  // "partly_unreadable" (December 2026).
  if ((file.extractor_version ?? 0) >= 2) return 0;
  // OCR was tried but a large share of pages has no text: older extractions dropped pages whose OCR ran
  // out of time without saying so (a 110-page scanned document kept 50 pages, "ok_ocr").
  return withoutText >= 5 && withoutText / pages >= 0.25 ? withoutText : 0;
}

/** Normalizes stray PDF bullet glyphs, collapses excessive blank lines and removes pages of glyph codes. */
export function cleanAttachmentText(raw: string | undefined | null): string {
  return cleanAttachmentTextDetailed(raw).text;
}

/** Extracts a 1-based page range when `--- Page N ---` markers are present. */
export function filterByPageRange(text: string, pageStart?: number, pageEnd?: number): string {
  if (pageStart === undefined && pageEnd === undefined) return text;
  const start = pageStart ?? 1;
  const end = pageEnd ?? Number.MAX_SAFE_INTEGER;
  const markerRe = /^---\s*Page\s+(\d+)\s*---\s*$/gm;
  const matches: Array<{page: number; index: number}> = [];
  let m: RegExpExecArray | null;
  while ((m = markerRe.exec(text)) !== null) {
    matches.push({page: Number(m[1]), index: m.index});
  }
  if (!matches.length) return text;
  const parts: string[] = [];
  for (let i = 0; i < matches.length; i++) {
    const cur = matches[i];
    if (cur.page < start || cur.page > end) continue;
    const nextIndex = i + 1 < matches.length ? matches[i + 1].index : text.length;
    parts.push(text.slice(cur.index, nextIndex).trim());
  }
  return parts.join("\n\n");
}

/** Fetches and gunzips `notices/<noticeId>.json.gz` from R2. Returns null if missing or unreadable. */
export async function fetchAttachmentBundle(
  bucket: AttachmentsBucket | undefined,
  noticeId: string,
  opts?: {useMemCache?: boolean; throwOnError?: boolean},
): Promise<RawAttachmentBundle | null> {
  if (!bucket) return null;
  const normalizedId = noticeId.toLowerCase();
  const key = `notices/${normalizedId}.json.gz`;
  const useCache = opts?.useMemCache ?? hasEdgeRuntime();
  if (useCache) {
    const cached = getCachedBundle(normalizedId);
    if (cached.hit) return cached.bundle;
  }

  // Not shared between requests: a load dies with the request that started it.
  try {
    const obj = await bucket.get(key);
    if (!obj?.body) {
      if (useCache) setCachedBundle(normalizedId, null, 64);
      return null;
    }
    const decompressed = obj.body.pipeThrough(new DecompressionStream("gzip"));
    const jsonText = await new Response(decompressed).text();
    const parsed = JSON.parse(jsonText) as RawAttachmentBundle;
    if (!parsed || typeof parsed !== "object") {
      if (useCache) setCachedBundle(normalizedId, null, 64);
      return null;
    }
    if (useCache) {
      // Estimate heap footprint (~2 bytes per UTF-16 char of the JSON payload).
      setCachedBundle(normalizedId, parsed, jsonText.length * 2);
    }
    return parsed;
  } catch (err) {
    if (opts?.throwOnError) throw err;
    return null;
  }
}

/** Status shown for a file with no extracted text. The extractor marked some such files "ok" (image-less
 *  scanned or vector-drawn PDFs, December 2026); an empty file is never reported as a clean extraction. */
export const NO_TEXT_STATUS = "no_text_extracted";
/** Status shown for a file with some pages whose text could not be read (glyph codes or OCR failure). */
export const PARTLY_UNREADABLE_STATUS = "partly_unreadable";

export function attachmentDisplayStatus(status: string | undefined, chars: number, unreadablePages = 0, pagesUnread = 0): string {
  const st = status ?? "unknown";
  const ok = st === "ok" || st.startsWith("ok_");
  if (chars === 0 && ok) return NO_TEXT_STATUS;
  if ((unreadablePages > 0 || pagesUnread > 0) && (st === "ok" || st === "ok_ocr")) return PARTLY_UNREADABLE_STATUS;
  return st;
}

export const CHECKBOX_NOTE = "[This form has checkboxes. This text lists every option and does not show which boxes are checked. Open the original file to see the selections.]";

// The printed title of SF 30, SF 1449 and DD Form 254, and a heading found only on the form itself. A file is one of these
// forms when the title is near its start and the heading is there too; a document that only names a form has no heading.
const CHECKBOX_FORMS: Array<[title: RegExp, heading: RegExp]> = [
  [/AMENDMENT\s+OF\s+SOLICITATION\s*\/\s*MODIFICATION\s+OF\s+CONTRACT/i,
    /THIS\s+ITEM\s+(?:ONLY\s+)?APPLIES\s+(?:ONLY\s+)?TO\s+(?:AMENDMENTS\s+OF\s+SOLICITATIONS|MODIFICATIONS?\s+OF\s+CONTRACTS)/i],
  [/SOLICITATION\s*\/\s*CONTRACT\s*\/\s*ORDER\s+FOR\s+COMMERCIAL/i, /OFFEROR\s+TO\s+COMPLETE\s+BLOCKS|METHOD\s+OF\s+SOLICITATION/i],
  [/CONTRACT\s+SECURITY\s+CLASSIFICATION\s+SPECIFICATION/i, /THIS\s+SPECIFICATION\s+IS\s+FOR/i],
];
// A mark kept beside an option ("[X] is extended", "X UNRESTRICTED OR"): that text does show what is checked. So does the
// form data the attachments job lists for a dynamic form.
const SHOWN_MARK = /(?:[\u2611\u2612\u2713\u2714\u2718]|\[ ?x ?\]|(?<![\w(])_*x_*)[ \t]*(?:is\s+(?:not\s+)?extended|is\s+not\s*,|is\s+required\s+to\s+sign|the\s+above\s+number|unrestricted|set\s+aside|see\s+addendum)/i;
const FORM_DATA = "=== Form content (dynamic XFA form";

function hasFlattenedCheckboxes(text: string): boolean {
  const start = text.slice(0, 20_000);
  return CHECKBOX_FORMS.some(([title, heading]) => {
    const at = start.search(title);
    return at >= 0 && at < 6000 && heading.test(start);
  }) && !SHOWN_MARK.test(start) && !text.includes(FORM_DATA);
}

/** What the attachments job left out of a long workbook, from the marks it wrote in the text. It also marks a sheet whose
 *  rows are formatted but empty, so a sheet counts only when nine tenths of the rows it read hold something. */
function leftOutOfWorkbook(text: string): string {
  if (!text.includes("\n... [truncated")) return "";
  const cut = new Map<string, string[]>();
  const parts = text.split(/^=== Sheet: (.*) ===$/m);
  for (let i = 1; i < parts.length; i += 2) {
    const mark = /^\.\.\. \[truncated >([\d,]+) rows\]$/m.exec(parts[i + 1]);
    if (!mark) continue;
    const limit = Number(mark[1].replace(/,/g, ""));
    let lines = parts[i + 1].slice(0, mark.index).split("\n").filter(line => line.trim());
    // More lines than rows read: some cells hold several lines, so count only lines that start a row of cells.
    if (lines.length > limit + 1) lines = lines.filter(line => line.includes(" | "));
    if (lines.length >= 0.9 * limit) cut.set(mark[1], [...(cut.get(mark[1]) ?? []), parts[i].trim()]);
  }
  const out = [...cut].map(([rows, sheets]) => sheets.length === 1
    ? `rows after ${rows} on sheet ${sheets[0]}`
    : `rows after ${rows} on ${sheets.length} sheets (${sheets.slice(0, 5).join("; ")}${sheets.length > 5 ? `; and ${sheets.length - 5} more` : ""})`);
  const omitted = /^\.\.\. \[truncated: (\d+) additional sheets omitted/m.exec(text);
  if (omitted) out.push(omitted[1] === "1" ? "the last sheet" : `the last ${omitted[1]} sheets`);
  return out.join(", and ");
}

export const OLDER_READER_NOTE = "[This file was read by an older reader and is waiting to be read again. Tables may appear after the other text, text in boxes or form fields may be missing, and spreadsheet values may not line up with their headings.]";

// The attachments job reads these kinds with a newer reader, which puts its own notes in the text (attachment_reader.py;
// READERS in the job). Judged by each file's own version: a bundle can hold files of both.
const NEWER_READER = 3;
const NEWER_READER_KINDS = /\.(?:docx?|xlsx?|xlsm|rtf)$/i;
const CUT_NOTE = /\[This file is too long to be read whole\. Left out: [^\n]*\]$/;

function waitsForNewerReader(file: RawAttachmentFile): boolean {
  return NEWER_READER_KINDS.test(file.filename) && !file.pdf_pages && (file.reread_tried ?? 0) < NEWER_READER;
}

/** Notes on what a file's text cannot show: pages read by OCR, checkboxes on flattened forms, rows or sheets of a
 *  long workbook that were not read, and a file still to be read again. */
export function attachmentTextNotes(file: RawAttachmentFile, text: string): string[] {
  if (!text) return [];
  if ((file.extractor_version ?? 1) >= NEWER_READER) {
    // Its text says all this itself, but what was cut only at the very end, which a first part does not reach.
    const cut = file.status === "ok_cut" ? CUT_NOTE.exec(text) : null;
    return cut ? [cut[0]] : [];
  }
  const notes: string[] = [];
  if (waitsForNewerReader(file)) notes.push(OLDER_READER_NOTE);
  // Only a status of ok_ocr... says OCR gave text; scanned_pages alone also counts pages it found blank.
  // Pages that say so themselves need no note on the file.
  if (file.status?.startsWith("ok_ocr") && file.scanned_pages && file.pdf_pages && !IMAGE_PAGE.test(text)) {
    notes.push(`[${file.scanned_pages} of this file's ${file.pdf_pages} pages were read from images, and this text does not say which. Check figures against the original file.]`);
  }
  if (hasFlattenedCheckboxes(text)) notes.push(CHECKBOX_NOTE);
  const leftOut = leftOutOfWorkbook(text);
  if (leftOut) notes.push(`[This file is too long to be read whole. Left out: ${leftOut}. Open the original on SAM.gov.]`);
  return notes;
}

/** Whether a file's notes say that it was too long to be read whole. */
export const wasCut = (notes?: string[]): boolean => Boolean(notes?.some(note => CUT_NOTE.test(note)));

/** Builds a lightweight manifest (no file text). */
export function buildAttachmentManifest(bundle: RawAttachmentBundle, fallbackNoticeId?: string): AttachmentManifest {
  const files = Array.isArray(bundle.files) ? bundle.files : [];
  const skipped = Array.isArray(bundle.skipped) ? bundle.skipped : [];
  return {
    available: true,
    notice_id: (bundle.notice_id || fallbackNoticeId || "").toLowerCase(),
    solicitation_number: bundle.solicitation_number ?? null,
    extracted_at: bundle.extracted_at ?? null,
    total_files: files.length,
    total_links: typeof bundle.total_links === "number" ? bundle.total_links : files.length + skipped.length,
    files: files.map((f, index) => {
      const cleaned = f.text !== undefined ? getCleanedFile(bundle, index, f.text) : undefined;
      const chars = cleaned ? cleaned.text.length : (typeof f.chars === "number" ? f.chars : 0);
      const notes = cleaned?.notes ?? [];
      return {
        index,
        filename: f.filename,
        chars,
        pdf_pages: typeof f.pdf_pages === "number" ? f.pdf_pages : 0,
        scanned_pages: typeof f.scanned_pages === "number" ? f.scanned_pages : 0,
        status: attachmentDisplayStatus(f.status, chars, cleaned?.unreadable_pages ?? 0, cleaned ? pagesNeverRead(f, cleaned) : 0),
        ...(notes.length ? {notes} : {}),
      };
    }),
    skipped,
  };
}

// What the text itself says of a whole file, a page or a sheet (attachment_reader.py). Someone reading the text sees it there;
// someone shown only a passage does not.
const WHOLE_FILE_SAYS = /^(?:\[This form has checkboxes\. [^\n]*\]|\[This file is a marked-up copy\. [^\n]*\]|\[Old Word format \(\.doc\): [^\n]*\])$/gm;
const SECTION_SAYS = /^(?:\[This page was read from an image\. [^\n]*\]|\[Struck-out wording on this page [^\n]*\]|\[This sheet is hidden in the file\.\]|\[Blank cells of this sheet [^\n]*\])$/gm;
const SECTION = /^(?:---\s*Page\s+\d+\s*---[ \t]*|=== (?:Sheet: (.*)|Slide (\d+)|Notes (\d+)) ===)$/gm;

export interface PassagePlace {
  sheet?: string;
  slide?: number;
  /** What the page or sheet says of its own text. */
  notes?: string[];
}
/** For passages of one file: its notes, and the sheet or slide each is on with what that says of itself. `places`: where each
 *  passage's first match is in the text. */
export function attachmentPassageContext(bundle: RawAttachmentBundle, index: number, places: number[]): {notes: string[]; places: PassagePlace[]} {
  const {text, notes} = getCleanedFile(bundle, index, bundle.files?.[index]?.text);
  const sections = [...text.matchAll(SECTION)];
  const said = new Map<number, string[]>();
  return {
    notes: [...new Set([...notes, ...text.match(WHOLE_FILE_SAYS) ?? []])],
    places: places.map(at => {
      const i = sections.filter(section => section.index <= at).length - 1;
      if (i < 0) return {};
      const [, sheet, slide, slideNotes] = sections[i];
      if (!said.has(i)) said.set(i, [...new Set(text.slice(sections[i].index, sections[i + 1]?.index).match(SECTION_SAYS) ?? [])]);
      const says = said.get(i)!;
      return {...(sheet === undefined ? {} : {sheet: sheet.trim()}), ...(slide ?? slideNotes ? {slide: Number(slide ?? slideNotes)} : {}), ...(says.length ? {notes: says} : {})};
    }),
  };
}

/** Left out when places in two forms of a text are matched: what cleaning a page takes out, moves or turns into a space. */
const NOT_SOLID = /[\s\u0001-\u001f\u007f-\u009f\uf020]/;

/** Places in a file's text as the attachment index counts them, in the text get_opportunity shows. The index has pages of glyph codes as
 *  they are stored, where here a note stands for them, so whatever follows such a page is somewhere else. `chars`: the length the index
 *  gives the text. A place on a page that is not shown becomes that page's beginning. */
export function shownPlaces(bundle: RawAttachmentBundle, index: number, chars: number, places: number[]): number[] {
  const raw = bundle.files?.[index]?.text;
  const {text} = getCleanedFile(bundle, index, raw);
  if (text.length === chars || !raw) return places;
  if (!text) return places.map(() => 0);
  const read = trimLines(withoutCarriage(raw));
  const [from, to] = [read, text].map(all => [0, ...[...all.matchAll(PAGE_MARKER_COUNT)].map(({index}) => index)]);
  // The index is of another text: it can be a little behind the files.
  if (read.length !== chars || from.length !== to.length) return places;
  return places.map(place => {
    const page = from.filter(start => start <= place).length - 1;
    const shown = text.slice(to[page], to[page + 1]), stored = read.slice(from[page], from[page + 1]);
    if ([UNREADABLE_PAGE_TEXT, VIEWER_PLACEHOLDER_PAGE_TEXT].some(note => shown.includes(note) && !stored.includes(note))) return to[page];
    let before = 0;
    for (let i = from[page]; i < place; i++) if (!NOT_SOLID.test(read[i])) before++;
    let at = 0;
    for (; at < shown.length; at++) if (!NOT_SOLID.test(shown[at]) && before-- === 0) break;
    return to[page] + at;
  });
}

/** Resolves a single file by 0-based index or filename (exact, then case-insensitive). */
export function findAttachmentFile(
  bundle: RawAttachmentBundle,
  selector: {index?: number; filename?: string},
): {index: number; file: RawAttachmentFile} | null {
  const files = Array.isArray(bundle.files) ? bundle.files : [];
  if (selector.index !== undefined) {
    if (!Number.isInteger(selector.index) || selector.index < 0 || selector.index >= files.length) return null;
    return {index: selector.index, file: files[selector.index]};
  }
  if (selector.filename !== undefined) {
    const target = selector.filename.trim();
    if (!target) return null;
    const exact = files.findIndex(f => f.filename === target);
    if (exact >= 0) return {index: exact, file: files[exact]};
    const lower = target.toLowerCase();
    const ci = files.findIndex(f => f.filename.toLowerCase() === lower);
    if (ci >= 0) return {index: ci, file: files[ci]};
  }
  return null;
}

/** Returns cleaned and optionally page-filtered + character-sliced text for one attachment file. */
export function extractAttachmentFileSlice(
  bundle: RawAttachmentBundle,
  selector: {index?: number; filename?: string},
  options: {offset?: number; maxChars?: number; pageStart?: number; pageEnd?: number} = {},
): AttachmentFileSlice | null {
  const hit = findAttachmentFile(bundle, selector);
  if (!hit) return null;
  const {index, file} = hit;
  let cleaned = getCleanedFileText(bundle, index, file.text);
  if (options.pageStart !== undefined || options.pageEnd !== undefined) {
    cleaned = filterByPageRange(cleaned, options.pageStart, options.pageEnd);
  }
  const totalChars = cleaned.length;
  const offset = Math.max(0, options.offset ?? 0);
  const maxChars = Math.max(1, options.maxChars ?? DEFAULT_MCP_ATTACHMENT_MAX_CHARS);
  const slice = offset < totalChars ? cleaned.slice(offset, offset + maxChars) : "";
  const nextPos = offset + slice.length;
  const hasMore = nextPos < totalChars;
  const notes = getCleanedFile(bundle, index, file.text).notes.filter(note => !slice.includes(note));
  return {
    index,
    filename: file.filename,
    status: (() => {
      const full = getCleanedFile(bundle, index, file.text);
      return attachmentDisplayStatus(file.status, full.text.length, full.unreadable_pages, pagesNeverRead(file, full));
    })(),
    pdf_pages: typeof file.pdf_pages === "number" ? file.pdf_pages : 0,
    scanned_pages: typeof file.scanned_pages === "number" ? file.scanned_pages : 0,
    chars: totalChars,
    total_chars: totalChars,
    offset,
    returned_chars: slice.length,
    has_more: hasMore,
    next_offset: hasMore ? nextPos : null,
    ...(notes.length ? {notes} : {}),
    text: slice,
  };
}

/** Returns all files' cleaned text for single-notice export, safely capped at maxTotalChars. */
export function buildAttachmentAllFiles(
  bundle: RawAttachmentBundle,
  fallbackNoticeId?: string,
  maxTotalChars = MAX_EXPLORER_ALL_FILES_CHARS,
): AttachmentAllFilesPayload {
  const manifest = buildAttachmentManifest(bundle, fallbackNoticeId);
  const rawFiles = Array.isArray(bundle.files) ? bundle.files : [];
  let remaining = Math.max(0, maxTotalChars);
  let anyTruncated = false;
  const files = manifest.files.map(({notes, ...entry}, idx) => {
    // A note the text shown here ends with is not given twice.
    const withText = (text: string, truncated: boolean) => {
      const others = notes?.filter(note => !text.includes(note));
      return {...entry, ...(others?.length ? {notes: others} : {}), text, truncated};
    };
    if (remaining === 0) {
      const hasAnyText = Boolean(rawFiles[idx]?.text && rawFiles[idx]!.text!.trim().length > 0);
      if (hasAnyText) anyTruncated = true;
      return withText("", hasAnyText);
    }
    const cleaned = getCleanedFileText(bundle, idx, rawFiles[idx]?.text);
    if (cleaned.length <= remaining) {
      remaining -= cleaned.length;
      return withText(cleaned, false);
    }
    anyTruncated = true;
    const text = cleaned.slice(0, remaining);
    remaining = 0;
    return withText(text, true);
  });
  return {
    ...manifest,
    truncated: anyTruncated,
    max_total_chars: maxTotalChars,
    files,
  };
}

/** Status of OCR text that reads as drawing or image noise (few real words); the text is kept but unreliable. */
export const OCR_NOISY_STATUS = "ok_ocr_noisy";

/** The attachments job's heartbeat (R2 `_status.json`), summarized for get_data_status: when it last ran,
 *  whether it was healthy, which posted dates it covers, and what is still waiting to be read or re-read. */
export async function attachmentCoverage(bucket: AttachmentsBucket | undefined, now = new Date()): Promise<Record<string, unknown>> {
  const unavailable = (why: string) => ({available: false, stale: true, notes: [`Attachment extraction status is unavailable (${why}); extracted attachment text may be missing or out of date.`]});
  if (!bucket) return unavailable("not configured");
  let st: Record<string, unknown>;
  try {
    const obj = await bucket.get("_status.json");
    if (!obj?.body) return unavailable("no heartbeat");
    st = JSON.parse(await new Response(obj.body).text());
    if (!st || typeof st !== "object") return unavailable("unreadable heartbeat");
  } catch {
    return unavailable("unreadable heartbeat");
  }
  const num = (v: unknown) => (typeof v === "number" && Number.isFinite(v) ? v : null);
  const lastRun = typeof st.last_run_at === "string" ? Date.parse(st.last_run_at) : NaN;
  const runAgeHours = Number.isFinite(lastRun) ? Math.round(((now.getTime() - lastRun) / 3_600_000) * 10) / 10 : null;
  const ok = st.ok === true;
  // The job runs every 4 hours; the hosted health check fails after 12.
  const stale = !ok || runAgeHours === null || runAgeHours > 12;
  const pending = num(st.queue_pending) ?? 0;
  const unindexed = num(st.bundles_unindexed) ?? 0;
  const incomplete = num(st.incomplete_notices) ?? 0;
  const retention = num(st.retention_days) ?? 90;
  const notes: string[] = [];
  if (runAgeHours === null) notes.push("Attachment extraction has no recorded run; extracted attachment text may be missing.");
  else if (runAgeHours > 12) notes.push(`Attachment extraction last ran ${Math.round(runAgeHours)} hours ago (it runs every 4 hours); attachments of recently posted or changed notices may be missing.`);
  if (!ok) notes.push(`Attachment extraction's last run reported a problem${typeof st.last_error === "string" && st.last_error ? `: ${st.last_error}` : ""}. Extracted attachment text may be incomplete.`);
  if (pending || unindexed || incomplete) {
    notes.push(`Some extracted attachment text is still being finished or re-read: ${pending} notice${pending === 1 ? "" : "s"} on the retry queue` +
      (incomplete ? `, ${incomplete} with attachment links not read yet` : "") +
      (unindexed ? `, ${unindexed} older bundle${unindexed === 1 ? "" : "s"} not yet checked for files to re-read` : "") +
      ". Each file's status in get_opportunity says when its text is partial or missing.");
  }
  return {
    available: true,
    stale,
    ok,
    last_run_at: st.last_run_at ?? null,
    run_age_hours: runAgeHours,
    coverage: `Public attachments of active notices posted in the last ${retention} days${typeof st.coverage_from === "string" ? ` (oldest kept: ${st.coverage_from})` : ""}; attachments of archived notices, external portals and Login.gov/CUI-restricted files are not included.`,
    coverage_from: st.coverage_from ?? null,
    newest_posted_date: st.newest_posted_date ?? null,
    notices: num(st.notices_total),
    files: num(st.files_total),
    extractor_version: num(st.extractor_version),
    retry_queue: {pending, oldest_days: num(st.queue_oldest_days), incomplete_notices: incomplete,
      files_to_reextract: num(st.files_to_reextract) ?? 0, bundles_unindexed: unindexed},
    changed_at: st.changed_at ?? null,
    notes,
  };
}
