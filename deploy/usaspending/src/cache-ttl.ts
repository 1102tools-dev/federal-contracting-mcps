// Edge L1 TTLs (seconds). Aligns with Python L2's 15-minute _data_version()
// check so nightly reloads and Oct 1 fiscal-year rollovers never stay stale
// at the edge (freshness metadata stays at 5m).
export const DEFAULT_CACHE_TTL = 900;

export const USASPENDING_CACHE_TTL: Record<string, number> = {
  awards_last_updated: 300,
  get_agency_overview: 900,
  get_agency_awards: 900,
  get_award_detail: 900,
  get_transactions: 900,
  get_award_funding: 900,
  get_award_funding_rollup: 900,
  get_award_subaward_count: 900,
  get_award_federal_account_count: 900,
  get_award_transaction_count: 900,
  get_idv_children: 900,
  get_idv_amounts: 900,
  get_idv_funding: 900,
  get_idv_funding_rollup: 900,
  get_idv_activity: 900,
  lookup_piid: 900,
  get_recipient_profile: 900,
  get_recipient_children: 900,
  get_naics_details: 900,
  get_psc_filter_tree: 900,
  get_state_profile: 900,
  get_award_types_reference: 900,
  get_def_codes_reference: 900,
  get_glossary: 900,
  list_toptier_agencies: 900,
  list_states: 900,
  get_submission_periods: 900,
  get_federal_account_detail: 900,
  get_federal_account_object_classes: 900,
  get_federal_account_program_activities: 900,
  get_federal_account_fy_snapshot: 900,
};
