export type Dataset = "opportunities" | "exclusions" | "entities" | "entity_updates";
export function dataFreshness(kind: Dataset, fileDate: string | null | undefined, now = new Date()) {
  // Stale only once the NEXT file is overdue. Counted from 00:00 UTC on the file date:
  // opportunities post about 04:30 UTC the next day and load on the 2-hourly runs (24 + 8.5,
  // plus margin); exclusions post 12:15-16:15 UTC the next day (24 + 16.25 + a 2-hour load
  // cycle, plus margin). The old 30 / 36 hours flagged on-time data as stale every day.
  // entity_updates (the origin's daily entity copy): the date is the last SAM.gov US Eastern day applied. A day ends
  // at 04:00-05:00 UTC the next day and loads on the next 2-hourly run, so the newest date is normally 29-55 hours old.
  const threshold = kind === "entities" ? 40 * 24 : kind === "exclusions" ? 44 : kind === "entity_updates" ? 60 : 36;
  const timestamp = fileDate && /^\d{4}-\d{2}-\d{2}$/.test(fileDate) ? Date.parse(fileDate + "T00:00:00Z") : NaN;
  const valid = Number.isFinite(timestamp) && new Date(timestamp).toISOString().slice(0, 10) === fileDate;
  const age = valid ? Math.max(0, (now.getTime() - timestamp) / 3_600_000) : null;
  const stale = age === null || age > threshold;
  return {
    stale, file_age_hours: age === null ? null : Math.round(age * 100) / 100,
    stale_after_hours: threshold,
    freshness_basis: "Source file date at 00:00 UTC; posting time is not stored, so age is conservative and is not based on load time.",
    notes: !stale ? [] : [age === null
      ? `SAM.gov ${kind} freshness is unavailable because no valid source file date is loaded. Confirm current information on SAM.gov.`
      : kind === "entity_updates"
        ? `STALE SAM.gov entity data: registrations are updated only through ${fileDate}, more than ${threshold} hours ago. The daily update may be delayed; confirm current information on SAM.gov.`
        : `STALE SAM.gov ${kind} data: the ${fileDate} public file is older than ${kind === "entities" ? "40 days" : `${threshold} hours`}. Refresh may be delayed; confirm current information on SAM.gov.`],
  };
}
export function noMatchSummary(fileDate: string | null | undefined) {
  return `No record matched these filters in ${fileDate ? `the ${fileDate} public file` : "a loaded public file"}. This is not a clearance or eligibility determination; confirm on SAM.gov.`;
}
export function entityNoMatchSummary(fileDate: string | null | undefined) {
  return `${noMatchSummary(fileDate)} SAM.gov lets registrants hide their record from public view, and those records are not in the public file, so no match does not mean the entity is unregistered. Confirm on SAM.gov with federal access, or ask the vendor for its UEI.`;
}
/** Today's date (YYYY-MM-DD) in US Eastern time, SAM.gov's own clock for archive and expiration dates. */
export function easternDate(now: Date): string {
  return new Intl.DateTimeFormat("en-CA", {timeZone: "America/New_York", year: "numeric", month: "2-digit", day: "2-digit"}).format(now);
}

const EASTERN_PARTS = new Intl.DateTimeFormat("en-US", {
  timeZone: "America/New_York", hourCycle: "h23",
  year: "numeric", month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", second: "2-digit",
});
/** Minutes US Eastern time is ahead of UTC at an instant (-300 standard, -240 daylight). */
function easternOffsetMinutes(utcMs: number): number {
  const p = Object.fromEntries(EASTERN_PARTS.formatToParts(new Date(utcMs)).map(x => [x.type, x.value]));
  const wall = Date.UTC(Number(p.year), Number(p.month) - 1, Number(p.day), Number(p.hour), Number(p.minute), Number(p.second));
  return Math.round((wall - Math.floor(utcMs / 1000) * 1000) / 60_000);
}
const NAIVE_TIME = /^(\d{4}-\d{2}-\d{2})[ T](\d{2}):(\d{2})(?::(\d{2}))?(?:\.\d+)?$/;
const offsetLabel = (minutes: number) => `${minutes < 0 ? "-" : "+"}${String(Math.floor(Math.abs(minutes) / 60)).padStart(2, "0")}:${String(Math.abs(minutes) % 60).padStart(2, "0")}`;
/** A zone-less wall-clock time in US Eastern ("2026-11-20 15:17:27", SAM.gov's PostedDate) as an instant, or
 *  undefined when the text is not a zone-less date and time. */
function easternWall(value: unknown): {utcMs: number; offset: number; wall: string} | undefined {
  const m = typeof value === "string" ? NAIVE_TIME.exec(value.trim()) : null;
  if (!m) return undefined;
  const wall = `${m[1]}T${m[2]}:${m[3]}:${m[4] ?? "00"}`;
  const asUtc = Date.parse(wall + "Z");
  if (!Number.isFinite(asUtc)) return undefined;
  let offset = easternOffsetMinutes(asUtc - -300 * 60_000);
  offset = easternOffsetMinutes(asUtc - offset * 60_000);
  return {utcMs: asUtc - offset * 60_000, offset, wall};
}
/** SAM.gov's zone-less posting time (US Eastern) with its Eastern UTC offset, e.g. "2026-11-20T15:17:27-05:00".
 *  Other values come back unchanged. */
export function easternTimestamp(value: unknown): unknown {
  const t = easternWall(value);
  return t ? `${t.wall}${offsetLabel(t.offset)}` : value;
}
/** SAM.gov's zone-less posting time (US Eastern) in UTC, "YYYY-MM-DDTHH:MM:SSZ", or undefined. */
export function easternToUtcIso(value: unknown): string | undefined {
  const t = easternWall(value);
  return t ? new Date(t.utcMs).toISOString().slice(0, 19) + "Z" : undefined;
}
/** The UTC offset ("-05:00") at which a zone-less local deadline equals its stored UTC instant, or undefined.
 *  A date-only deadline is the end of that day. */
export function assumedDeadlineOffset(local: unknown, utc: unknown): string | undefined {
  if (typeof local !== "string" || typeof utc !== "string") return undefined;
  const text = local.trim();
  const wall = /^\d{4}-\d{2}-\d{2}$/.test(text) ? `${text}T23:59:59` : NAIVE_TIME.test(text) ? text.replace(" ", "T").replace(/\.\d+$/, "") : undefined;
  if (!wall) return undefined;
  const localMs = Date.parse((wall.length === 16 ? wall + ":00" : wall) + "Z"), utcMs = Date.parse(utc);
  if (!Number.isFinite(localMs) || !Number.isFinite(utcMs)) return undefined;
  const minutes = Math.round((localMs - utcMs) / 60_000);
  if (Math.abs(minutes) > 14 * 60) return undefined;
  return offsetLabel(minutes);
}
/** True when an offset ("-05:00") is US Eastern's at that UTC instant. */
export function isEasternOffsetAt(offset: string, utc: unknown): boolean {
  const utcMs = typeof utc === "string" ? Date.parse(utc) : NaN;
  return Number.isFinite(utcMs) && offsetLabel(easternOffsetMinutes(utcMs)) === offset;
}
