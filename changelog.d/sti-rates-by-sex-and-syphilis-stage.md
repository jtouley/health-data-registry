### Added

- CDC's national STI Surveillance source (`cdc_sti_annual`) now holds CDC's own rates per 100,000 of chlamydia,
  gonorrhea and primary and secondary syphilis for men, for women and in total, 2015 to 2024 (2024 provisional),
  and reported syphilis cases by stage (primary and secondary, early non-primary non-secondary, unknown duration or
  late) among women and among men. Ask `get_series` for "gonorrhea" with `sex="men"`, or "syphilis" with
  `sex="women"`. The figures are read as CDC published them, from five more spreadsheets of the same data-files zip;
  nothing is added across sexes or stages, and CDC's Total rate stays its own figure, never Men plus Women.
- The `https_file` adapter reads several members of one zip as one table (`zip_members`), each row naming the
  member it came from (`member_field`), with each member's path and sha256 in the snapshot's manifest.
