### Changed

- `get_aligned_with_gbd` puts an IHME GBD call on a row only where GBD's figure could be its counterpart. Every other
  call is listed once as background, with its rows and why; a pathogen gets GBD's pathogen lookup, never its parent
  cause (#1302).
- A provisional year is no longer called part of a year, and provenance is given only for sources with rows (#1302).
- `suggest_datasets` cuts each source that can't answer to one short line, and for help planning a study puts the
  calls to run, in order, ahead of its table (#1302).
