### Fixed

- `query_sql` counts long quoted text in the query toward the size a value can grow to, limits a `strftime` format
  to 100 characters, and sizes a row value such as `(state, year)` like a list.
