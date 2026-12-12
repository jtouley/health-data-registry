### Added

- New sources, draft (contracts not yet reviewed): `cdc_tb_age_group` and `cdc_tb_race_ethnicity`, CDC's verified
  TB disease cases, percentages and incidence rates per 100,000 in the United States (the 50 states and DC) by age
  group and by race and ethnicity, 1993 to 2024, from the data tables of Reported Tuberculosis in the United States,
  2024, read as config on the `html_table` type. CDC's labels, footnote markers and its '--' (data not available)
  are kept as printed, never read as zero, and rates are CDC's own. The all-ages count answers a plain TB question
  for 1993 to 2024; get_series' `age_group` argument reads CDC's age-group counts ("TB in people 65 and older"); a
  question that names age ("TB rate by age") or race or ethnicity ("TB by race") gets each group's figures side by
  side. Race and ethnicity is not yet a `get_series` argument: that waits on its own change.
- The `column_groups` staging extension: a table that prints one block of columns per group (age group or race over
  'No.', '(%)' and 'Rate') becomes one row per group, every printed column named in the catalog, and a value the
  table prints no column for left empty. An extra or renamed group stops the load.

### Fixed

- `compare_rates` by group (`group_by`) through a source that holds each group as its own series compares the two
  groups asked once, named for the grouping, instead of once per series under a third group's name.
