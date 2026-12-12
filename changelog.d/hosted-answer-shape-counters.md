### Added

- The hosted server's hourly counters also count, for each catalog source a tool call read, roughly how many rows
  it read, roughly how long the answer was (or that it was too long to send), and whether the 5,000-row limit cut
  it short. Nothing a clinician asked or was answered is counted, and the counts stay on the server
  (`space/PRIVACY.md`). `health-data-registry caps-report` lists, from a saved copy of the server's log, how often
  each tool and source hit the row or size limit, so a source whose data needs summing up further shows up.
