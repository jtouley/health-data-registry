### Changed

- No row limit stops an answer any more: `get_series`, `query_sql` and the analysis tools return every row the
  question matches, in pages when the answer is long, instead of cutting it at 5,000 rows or refusing it. A `LIMIT`
  written in `query_sql` is kept as written.

### Added

- The hosted server's hourly counters also count, for each catalog dataset a tool call read, roughly how many rows
  it read and roughly how long the answer was. Nothing a clinician asked or was answered is counted, though a
  dataset's name can say which condition or place it covers (`space/PRIVACY.md`). The counts stay on the server.
  `health-data-registry caps-report` lists, from a saved copy of the server's log, how often each tool and dataset
  read 5,000 rows or more or gave a very large answer, so a dataset that needs grouping into fewer rows shows up.
