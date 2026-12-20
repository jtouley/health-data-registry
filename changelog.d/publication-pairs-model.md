### Changed

- `compare_publications` now reads its weekly pairs from a generated dbt model,
  `int_cdc_nndss_weekly_publication_pairs` (`make contracts`). The model has one row per reporting area,
  condition, reference year and MMWR week: the year's running total in its own table beside the same year to
  the same week in the next year's table, each pair with a status. Dash, suppressed and unpaired rows are kept,
  and an empty cell is never a zero. The tool runs the model's own SQL, so the pairing is defined once, and its
  answers are unchanged. dbt tests check the statuses and one row per key, and dbt unit tests cover each status
  (#926).
