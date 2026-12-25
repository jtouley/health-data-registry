### Changed

- Every tool's CSV prints plain column headings, such as "Rate per 100,000" and "95% interval, lower", instead of the
  field names; `fmt="json"` keeps the field names, and `query_sql` keeps the names its own query gives (#951).

### Fixed

- A refusal to add figures up describes what can't be added in clinical words and why, never by an internal name
  (#70).
- A case rate and a death rate for one condition are called one condition measured two ways, not two different
  things (#234).
- A rate or comparison row for a figure published once for an area says what it covers (for example "the ABCs
  surveillance areas or the United States (CDC does not say which)"), not only "as published" (#771).
- A hand-off to the IHME GBD connector for a year after 2023 says the call is for 2023, and a by-pathogen call for a
  measure GBD doesn't have says it returns another measure (#915).
- `get_aligned_with_gbd` for a place none of the sources covers says so and what to do next, instead of showing an
  empty table that reads as "no cases" (#795).
- A question naming an antifungal or its class ("fluconazole resistance in C. auris") finds CDC's resistance shares
  instead of saying no source reports them (#503).
- A hand-off to the IHME GBD connector says when its call is for 2023 rather than the year asked, wherever the call
  is given (#915).
