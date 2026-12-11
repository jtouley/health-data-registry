### Added

- Two sources from CMS's Provider Data Catalog (Care Compare), read through the `metastore_url` resolver:
  `cms_hai_state` (Healthcare Associated Infections - State, `k2ze-bqvw`) and `cms_hai_national` (`yd3s-jyhd`).
  Each state's standardized infection ratio (observed / predicted infections) for CLABSI, CAUTI, SSI after colon
  surgery and abdominal hysterectomy, MRSA bacteremia and C. difficile, with CMS's lower and upper confidence limits
  (published as rows of their own and returned beside the SIR), CMS's footnotes with their meanings, and the
  12-month reporting period; plus CMS's national values (1 for every measure, kept with an open question on what
  that is). Draft contracts 0.1.0, semantic models, generated staging, intermediate and facts
  (`fct_cms_hai_state`, `fct_cms_hai_national`). Series answer only questions about SIRs, predicted infections,
  hospitals or CMS, so a plain C. difficile or MRSA question still goes to the case-based sources. The hospital-level
  file is refused by the row guard (it publishes each hospital's address and telephone): issue #556.

- `get_series` finds a gated series by a declared alias of its condition beside one of its words ("C. difficile
  SIR" for CMS's "Clostridium Difficile (C.Diff)" SIR series), as it already did by the condition's own label.

- A contract can declare how the publisher writes a date (`customProperties.dateFormat`, a strptime layout such as
  CMS's `%m/%d/%Y`): staging reads it as a date and the raw layer keeps the text as sent. A semantic time dimension
  can declare grain `period_end` (a reporting period named by its last day, read as the year it ends in), and a
  series can declare `limit_of` (a confidence limit the publisher writes as a row of its own): `get_series` and
  `get_rate` return it beside its figure, while `compare_rates`, `get_trend` and `check_signal` leave it out.
