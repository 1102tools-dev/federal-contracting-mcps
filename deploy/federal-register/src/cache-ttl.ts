// Edge L1 TTLs (seconds): Federal Register publishes once per business day;
// documents/agencies stay fresh 12h, searches 1h, intraday public inspection 10m
// (matching Python's 10-minute L2 cache).
export const DEFAULT_CACHE_TTL = 3600;

export const FEDERAL_REGISTER_CACHE_TTL: Record<string, number> = {
  get_document: 43200,
  get_documents_batch: 43200,
  list_agencies: 43200,
  get_public_inspection: 600,
};

const EASTERN_DAY = new Intl.DateTimeFormat("en-CA", {
  timeZone: "America/New_York",
  year: "numeric",
  month: "2-digit",
  day: "2-digit",
});

/** Current calendar date in America/New_York (YYYY-MM-DD) for edge cache key rollover. */
export function easternDateVariant(now: Date = new Date()): string {
  return EASTERN_DAY.format(now);
}
