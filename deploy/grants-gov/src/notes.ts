// Every note an answer can carry has a code here, so the tool-call log can count
// which kinds of note people get without keeping any answer (outcomes.ts). The code
// is read back from the note's own words, because an answer kept in a cache has
// nothing else left to tell it by. Only our wording decides the code: what a note
// quotes (a search, a record's text) is never read for meaning and never logged.

/** Each code and how its notes begin or read. The first that fits is the note's code. */
export const NOTES = {
  // The data
  data_out_of_date: /^This data is out of date: /,
  text_may_be_cut: /^The title may be cut off: |^[a-z_ ]+(?:, [a-z_ ]+)* may be cut off: Grants\.gov's daily file limits /,
  contact_not_in_file: /^Grants\.gov's daily file has separate contact name and phone fields for forecasts only\./,
  // Agencies
  agency_blank: /^agency was blank, /,
  agency_not_matched: /^No agency name or code matched /,
  agency_too_general: /^agency ['"][^]*['"] is too general, so it matched nothing: /,
  agency_without_code: /^[A-Z][^()]* \([A-Z]+\) has no agency code on Grants\.gov\. /,
  agency_filed_elsewhere: /^\d+ of the matches (?:is a|are) [A-Za-z ]+ opportunit(?:y|ies) that Grants\.gov files under other departments' codes /,
  agency_list: /^agency ['"][^]*['"] was read as a list, and opportunities from any agency in it are included: /,
  agency_partial_name: /^agency ['"][^]* No agency has that exact name; these have a word that starts with it\./,
  agency_ambiguous: /^agency ['"][^]* For only one of these, use its code\./,
  agency_matched: /^agency ['"][^]* matched /,
  // Keywords
  keywords_blank: /^keywords was blank, /,
  keywords_filler_dropped: /^Not required in keywords: /,
  keywords_exclusion: /^(?:Opportunities|Attachments|Passages) that mention "[^]* were left out|^No passage found mentions "/,
  keywords_or_ignored: /^(?:OR|NEAR|\|)(?: and (?:OR|NEAR|\|))* (?:was|were) ignored in keywords: every word must match\./,
  keywords_symbol_ignored: new RegExp([
    /^\* was ignored after "/, /^(?:\*, )?\?, \^ and ~ were ignored /, /^(?:A dash with a space after it|! before a word) was ignored in keywords, /, /^Symbols are not searched, so /, /^[A-Za-z_]+: was ignored in keywords: /, /^"[^"]*" was read as "[^"]*", a number to look for; /,
    /^Symbols beside a word or number are not searched: /, /^"(?:not|\p{L}+n't)" was left out of the search\./u, /^NOT was ignored at the end of keywords: /, /^[^\p{L}\p{N}]+ was ignored in "[^]*": the only symbols matched are /u, /^A quotation mark in keywords has no partner, /,
  ].map(pattern => pattern.source).join("|"), "u"),
  keywords_read_as: /^Words in single quotes were read as a phrase: |^IT in keywords was read as information technology /,
  keywords_cost_sharing: /^(?:"(?:no|without)" was left out of the search\. )?Keywords find (?:opportunities|attachments) that mention cost sharing or matching, /,
  keywords_none_matched: /^Nothing matched: every word in keywords is required/,
  attachments_not_searched: /^Keywords here are matched against titles, [^]*, not attachments\./,
  // Other filters
  filters_none_matched: /^This opportunity does not match the [a-z_, ]+ filters?, |^The keywords match (?:\d+ opportunit(?:y|ies)(?: with the statuses searched)?|attachments), but /,
  eligibility_read_as: /^eligibility was read as: /,
  instruments_read_as: /^funding_instruments was read as: /,
  dates_read_as: /^(?:posted|closing)_(?:from|to) '\d{4}' was read as /,
  listing_blank: /^assistance_listing was blank, /,
  others_left_out: /^\d+ more opportunit(?:y matches|ies match) the rest of this search but lists? only "Others" /,
  unrestricted_left_out: /^\d+ more opportunit(?:y matches|ies match) the rest of this search but (?:is|are) filed as Unrestricted /,
  no_close_date_left_out: /^closing_from and closing_to leave out opportunities with no close date/,
  min_ceiling_left_out_blanks: /^(?:min_award_ceiling|max_award_ceiling|min_award_ceiling and max_award_ceiling) left out \d+ /,
  award_ceiling_placeholder: /^Grants\.gov has \$[\d,]+ as the award (?:ceiling|floor)(?: and \$1 as the award floor)?, which looks? like (?:a placeholder|placeholders), /,
  placeholder_ceilings_last: /^\d+ of the matches (?:has|have) an award ceiling that looks like a placeholder/,
  default_statuses: /^Only open \(posted\) and forecasted opportunities are included; /,
  // Paging
  paging_limit: /^Showing \d+ through \d+ of \d+\. Paging stops at offset /,
  more_pages: /^Showing \d+ through \d+ of \d+; call again /,
  offset_past_end: /^offset \d+ is past the last of /,
  // One opportunity
  forecast_dates_passed: /^\d+ of the matches (?:is a forecast|are forecasts) whose estimated close dates? |^This is a forecast, not an open opportunity\.[^]* That estimated close date has already passed, /,
  is_forecast: /^This is a forecast, not an open opportunity\./,
  no_close_date: /^No close date is given\./,
  category_explanation: /^Opportunity category explanation: /,
  number_shared: /^\d+ records have this opportunity number\./,
  number_list_cut: /^Only the newest \d+ are listed\./,
  // Attachments
  attachments_not_loaded: /^Attachments are not loaded yet, /,
  attachments_unavailable: /^Attachments could not be read just now\./,
  attachments_updating: /^Attachments are being updated, /,
  attachment_search_unavailable: /^Attachment search is unavailable right now\./,
  attachments_none: /^No attachments were found for this opportunity /,
  attachments_not_covered: /^Attachments are read for open and forecasted opportunities only, /,
  attachments_may_be_behind: /^This opportunity was updated on [\d-]+, and its attachments may not have been read since\. /,
  page_out_of_date: /^The agency's own page for this announcement \([^)]*\) says it (?:has|is) /,
  attachment_versions: /^This opportunity has more than one version of its announcement\. |^\d+ of the opportunities listed here (?:has|have) more than one version of (?:its|their) announcement\. /,
  attachment_has_no_text: /^This attachment has no text here: /,
  attachment_name_shared: /^\d+ attachments of this opportunity have this name, /,
  attachment_offset_past_end: /^attachment_offset \d+ is past the end of this attachment, /,
  record_left_out: /^The rest of this opportunity's record is left out when attachment_offset is above 0\. /,
  attachment_more_text: /^Characters \d+ through \d+ of \d+; /,
  words_not_found: /^Not found in any of this opportunity's attachments that have text: /,
  words_left_out: /^Found only in passages that were left out: /,
  attachments_without_text: /^\d+ of this opportunity's \d+ attachments? (?:has|have) no text here, so /,
  attachments_same_text: /^\d+ of this opportunity's \d+ attachments (?:has|have) the same text as another one, so /,
  more_passages: /^Showing \d+ of \d+ passages\. /,
  attachments_shared: /^\d+ opportunit(?:y matches|ies match) only through (?:a file that is|files that are) also attached /,
  attachment_text_only: /^Only the text of attachments is searched here, /,
  // Groups
  groups_overlap: /^Each count includes the offices under that agency[,.] /,
  whole_departments: /^Each group is a whole department or independent agency, /,
  counted_under_each: /^An opportunity that lists several values is counted under each, /,
  in_no_group: /^\d+ matching opportunit(?:y gives|ies give) no /,
  more_groups: /^Showing \d+ of \d+ groups; /,
} satisfies Record<string, RegExp>;

export type NoteCode = keyof typeof NOTES;
/** What a note no pattern fits is counted as, so it still shows up. */
export const UNLABELED = "unlabeled";

/** A note as answers carry it: text that note() made, so one without a code does not type-check. */
export type Note = string & {readonly __note: true};

export function noteCode(text: string): NoteCode | typeof UNLABELED {
  for (const code in NOTES) if (NOTES[code as NoteCode].test(text)) return code as NoteCode;
  return UNLABELED;
}

/** A note for an answer, with the code it is counted under. */
export function note(code: NoteCode, text: string): Note {
  // Wording that no longer fits its pattern would be counted wrongly: say so (the code only), and tests fail on it.
  if (noteCode(text) !== code) console.log(JSON.stringify({event: "note_miscounted", code}));
  return text as Note;
}
