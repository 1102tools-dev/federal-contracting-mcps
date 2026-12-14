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
export const MAX_EXPLORER_ALL_FILES_CHARS = 500_000;

/** Normalizes stray PDF bullet glyphs and collapses excessive blank lines. */
export function cleanAttachmentText(raw: string | undefined | null): string {
  if (!raw) return "";
  return raw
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
): Promise<RawAttachmentBundle | null> {
  if (!bucket) return null;
  const key = `notices/${noticeId.toLowerCase()}.json.gz`;
  try {
    const obj = await bucket.get(key);
    if (!obj?.body) return null;
    const decompressed = obj.body.pipeThrough(new DecompressionStream("gzip"));
    const jsonText = await new Response(decompressed).text();
    const parsed = JSON.parse(jsonText) as RawAttachmentBundle;
    if (!parsed || typeof parsed !== "object") return null;
    return parsed;
  } catch {
    return null;
  }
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
    files: files.map((f, index) => ({
      index,
      filename: f.filename,
      chars: typeof f.chars === "number" ? f.chars : (f.text?.length ?? 0),
      pdf_pages: typeof f.pdf_pages === "number" ? f.pdf_pages : 0,
      scanned_pages: typeof f.scanned_pages === "number" ? f.scanned_pages : 0,
      status: f.status ?? "unknown",
    })),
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
  let cleaned = cleanAttachmentText(file.text);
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
    status: file.status ?? "unknown",
    pdf_pages: typeof file.pdf_pages === "number" ? file.pdf_pages : 0,
    scanned_pages: typeof file.scanned_pages === "number" ? file.scanned_pages : 0,
    chars: typeof file.chars === "number" ? file.chars : (file.text?.length ?? 0),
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
    const cleaned = cleanAttachmentText(rawFiles[idx]?.text);
    if (cleaned.length <= remaining) {
      remaining -= cleaned.length;
      return {...item, text: cleaned, truncated: false};
    }
    anyTruncated = true;
    const text = remaining > 0 ? cleaned.slice(0, remaining) : "";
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
