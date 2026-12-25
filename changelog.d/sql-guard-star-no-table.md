### Fixed

- `query_sql` now refuses a `SELECT *` that names no table (such as `SELECT * FRO`) in plain words, with a next
  step (#1076).
