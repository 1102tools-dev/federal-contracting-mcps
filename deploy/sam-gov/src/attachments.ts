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
export const MAX_MCP_ATTACHMENT_MAX_CHARS = 30_000;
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
const inFlightBundleFetches = new Map<string, Promise<RawAttachmentBundle | null>>();
const cleanedTextCache = new WeakMap<RawAttachmentBundle, Map<number, string>>();

function hasEdgeRuntime(): boolean {
  return Boolean((globalThis as {caches?: {default?: unknown}}).caches?.default);
}

/** Clears the in-isolate attachment bundle LRU cache (used by tests). */
export function clearAttachmentBundleCache(): void {
  bundleMemCache.clear();
  bundleMemCacheBytes = 0;
  inFlightBundleFetches.clear();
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

function getCleanedFileText(bundle: RawAttachmentBundle, index: number, raw: string | undefined | null): string {
  let perBundle = cleanedTextCache.get(bundle);
  if (!perBundle) {
    perBundle = new Map<number, string>();
    cleanedTextCache.set(bundle, perBundle);
  }
  const cached = perBundle.get(index);
  if (cached !== undefined) return cached;
  const cleaned = cleanAttachmentText(raw);
  perBundle.set(index, cleaned);
  return cleaned;
}

/** Normalizes stray PDF bullet glyphs and collapses excessive blank lines. */
export function cleanAttachmentText(raw: string | undefined | null): string {
  if (!raw) return "";
  return raw
    .replace(/\u0000/g, "")
    .replace(/\r\n?/g, "\n")
    .replace(/[\uf0a7\uf0b7\uf076]/g, "•")
    .replace(/[ \t]+\n/g, "\n")
    .replace(/\n{3,}/g, "\n\n")
    .trim();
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
    const inflight = inFlightBundleFetches.get(normalizedId);
    if (inflight) return inflight;
  }

  const load = (async (): Promise<RawAttachmentBundle | null> => {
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
  })();

  if (useCache) {
    inFlightBundleFetches.set(normalizedId, load);
    try {
      return await load;
    } finally {
      if (inFlightBundleFetches.get(normalizedId) === load) {
        inFlightBundleFetches.delete(normalizedId);
      }
    }
  }
  return load;
}

/** Status shown for a file with no extracted text. The extractor marked some such files "ok" (image-less
 *  scanned or vector-drawn PDFs, December 2026); an empty file is never reported as a clean extraction. */
export const NO_TEXT_STATUS = "no_text_extracted";

export function attachmentDisplayStatus(status: string | undefined, chars: number): string {
  const st = status ?? "unknown";
  return chars === 0 && (st === "ok" || st.startsWith("ok_")) ? NO_TEXT_STATUS : st;
}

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
      const chars = f.text !== undefined ? getCleanedFileText(bundle, index, f.text).length : (typeof f.chars === "number" ? f.chars : 0);
      return {
        index,
        filename: f.filename,
        chars,
        pdf_pages: typeof f.pdf_pages === "number" ? f.pdf_pages : 0,
        scanned_pages: typeof f.scanned_pages === "number" ? f.scanned_pages : 0,
        status: attachmentDisplayStatus(f.status, chars),
      };
    }),
    skipped,
  };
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
  return {
    index,
    filename: file.filename,
    status: attachmentDisplayStatus(file.status, getCleanedFileText(bundle, index, file.text).length),
    pdf_pages: typeof file.pdf_pages === "number" ? file.pdf_pages : 0,
    scanned_pages: typeof file.scanned_pages === "number" ? file.scanned_pages : 0,
    chars: totalChars,
    total_chars: totalChars,
    offset,
    returned_chars: slice.length,
    has_more: hasMore,
    next_offset: hasMore ? nextPos : null,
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
  const files = manifest.files.map((item, idx) => {
    if (remaining === 0) {
      const hasAnyText = Boolean(rawFiles[idx]?.text && rawFiles[idx]!.text!.trim().length > 0);
      if (hasAnyText) anyTruncated = true;
      return {...item, text: "", truncated: hasAnyText};
    }
    const cleaned = getCleanedFileText(bundle, idx, rawFiles[idx]?.text);
    if (cleaned.length <= remaining) {
      remaining -= cleaned.length;
      return {...item, text: cleaned, truncated: false};
    }
    anyTruncated = true;
    const text = cleaned.slice(0, remaining);
    remaining = 0;
    return {...item, text, truncated: true};
  });
  return {
    ...manifest,
    truncated: anyTruncated,
    max_total_chars: maxTotalChars,
    files,
  };
}
