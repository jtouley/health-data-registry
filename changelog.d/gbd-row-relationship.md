### Changed

- `get_aligned_with_gbd` says on each row how it relates to GBD (#902). Three new columns sit before
  `suggested_gbd_call`: `gbd_relationship` (`comparable_candidate`, `context_only` or `unresolved`), `gbd_reasons`
  (reason codes separated by `;`, such as `year_outside_coverage`, `broader_pathogen_scope` or
  `measure_unsupported`) and `gbd_relationship_note` (one plain sentence). A row whose year is after GBD's last
  year, whose GBD cause or pathogen covers more or less than what was observed, or whose part of a place isn't the
  whole place, is `context_only` and carries no call; a GBD lookup worth reading as background is listed once in
  the new `gbd_context` section, never on a row. Every observed row is still returned.

  Migrating: read columns by name, not by position (`suggested_gbd_call` is still the last column). A client that
  joined rows to GBD on `suggested_gbd_call` alone should join only `comparable_candidate` rows, show
  `context_only` rows as background, and show GBD's figure for an `unresolved` row as unconfirmed, saying what is
  unknown. No GBD cause is yet declared to count the same infections as a condition (catalog `gbd.causes`
  `scope: same`), so until a maintainer reviews those mappings no row is `comparable_candidate`: an empty join is
  expected, not a finding.

### Fixed

- `get_aligned_with_gbd` no longer puts a GBD 2023 lookup on a later year's row (a 2025 C. auris count was given a
  2023 Candida spp. call), no longer drops the measure from a pathogen lookup so the connector's default measure
  stood in for case counts, and asks a pathogen lookup for the row's own year.
- The Refine my hypothesis workflow, and the GBD rules in the data conventions, no longer read GBD's uncertainty
  range as a test of reported counts.
