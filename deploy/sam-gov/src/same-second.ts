// Versions of a notice posted in the same second: get_opportunity and search_attachments go by the one rule here, which is written
// twice, for rows already read and for a query.
type Row = Record<string, any>;

/** Versions of this notice posted in the same second (the file's PostedDate has no fractions of a second).
 *  The loader then picks the "latest" by notice ID, which matched SAM.gov in only 48 of 97 such pairs
 *  (December 2026: SPRMM126QKA71 showed the version without "The due date is now 04 January 2027" as
 *  current, and the real current version said "A newer version of this notice exists"). */
export function sameSecondVersions(row: Row, siblings: Row[]): Row[] {
  if (!row.posted_at) return [];
  return siblings.filter(r => r && r.notice_id !== row.notice_id && r.posted_at === row.posted_at &&
    r.notice_type === row.notice_type &&
    (row.notice_type !== "Award Notice" || ((r.award_number ?? null) === (row.award_number ?? null) && (r.awardee ?? null) === (row.awardee ?? null))));
}

/** The same rule in SQL, for notices under one solicitation number: two of them are such versions when these are equal. NULL
 *  for a notice without a posting time. */
export const sameSecondKey = (o: string): string =>
  `CASE WHEN ${o}.posted_at <> '' THEN json_array(upper(${o}.solicitation_number), ${o}.posted_at, ${o}.notice_type, CASE ${o}.notice_type WHEN 'Award Notice' THEN json_array(${o}.award_number, ${o}.awardee) END) END`;
