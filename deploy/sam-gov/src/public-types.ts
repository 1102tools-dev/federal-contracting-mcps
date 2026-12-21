export type Statement = {all<T = Record<string, unknown>>(): Promise<{results: T[]}>};
export interface Database {
  prepare(sql: string): {bind(...values: unknown[]): Statement};
  // D1 runs a batch as one transaction, so its statements read one snapshot.
  batch?(statements: Statement[]): Promise<{results: any[]}[]>;
  // Optional retention span in years for a unified single-DB archive (e.g. 6).
  retentionYears?: number;
}
export class ToolError extends Error {}

/** USPS codes for the states, DC, territories and freely associated states, and the military AA/AE/AP. */
export const US_STATE_CODES = new Set([
  "AL", "AK", "AZ", "AR", "CA", "CO", "CT", "DE", "DC", "FL", "GA", "HI", "ID", "IL", "IN", "IA", "KS", "KY", "LA", "ME",
  "MD", "MA", "MI", "MN", "MS", "MO", "MT", "NE", "NV", "NH", "NJ", "NM", "NY", "NC", "ND", "OH", "OK", "OR", "PA", "RI",
  "SC", "SD", "TN", "TX", "UT", "VT", "VA", "WA", "WV", "WI", "WY",
  "AS", "GU", "MP", "PR", "VI", "UM", "FM", "MH", "PW", "AA", "AE", "AP",
]);
/** A made-up two-letter state code ("XX") answered a plain "no matches" (December 2026). It now gets an error,
 *  but only when nothing matched: SAM.gov's data has a few foreign two-letter codes that do match (office_state
 *  DF, Mexico City offices; entity provinces such as ON), and a real US code with no matches stays a no-match. */
export function unknownStateCodeError(key: string, value: unknown, matched: number, what: string): ToolError | undefined {
  if (matched !== 0 || typeof value !== "string") return undefined;
  const code = value.trim().toUpperCase();
  if (!/^[A-Z]{2}$/.test(code) || US_STATE_CODES.has(code)) return undefined;
  return new ToolError(`${key} "${code}" is not a US state, territory or military (AA, AE, AP) code, and no ${what} uses it. Use a two-letter USPS code such as VA or CA.`);
}
