### Added

- CDC's national STI Surveillance source (`cdc_sti_annual`) now holds CDC's own rates per 100,000 of chlamydia,
  gonorrhea and primary and secondary syphilis for men, for women and in total, 2015 to 2024 (2024 provisional),
  and reported syphilis cases by stage (primary and secondary, early non-primary non-secondary, unknown duration or
  late) among women and among men. Ask `get_series` for "gonorrhea" with `sex="men"`, or "syphilis" with
  `sex="women"`. The figures are read as CDC published them, from five more spreadsheets of the same data-files zip;
  nothing is added across sexes or stages, and CDC's Total rate stays its own figure, never Men plus Women.
- The `https_file` adapter reads several members of one zip as one table (`zip_members`), each row naming the
  member it came from (`member_field`), with each member's path and sha256 in the snapshot's manifest.

### Changed

- The STI product's `sti_us_annual` view (and the `fct_cdc_sti_annual` mart under it) changes grain at 0.2.0: it
  was one row per infection and year, and now holds the rows of six spreadsheets, each named by `data_file`, keyed
  by file, infection, year, sex and syphilis stage, with `sti` and `cases` empty on rows whose file has none. Read
  one `data_file` at a time: a plain sum of `cases` over the view would add the stage counts to total syphilis.
- `get_series` for chlamydia or gonorrhea, with no measure given, now also returns CDC's Total rate per 100,000
  beside the reported cases, as its own measure. The count series are unchanged. The rate of primary and secondary
  syphilis, and the syphilis stage counts, answer a question that asks for stages, names the stage or asks for a
  rate; a plain "syphilis" question gets the total syphilis counts and is told they exist.
- The rate tools give a syphilis stage count of women or of men no rate per 100,000 against the whole population,
  and say why.
