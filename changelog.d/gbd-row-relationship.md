### Changed

- `get_aligned_with_gbd` says on each row how it relates to GBD (#902), in a plain one-sentence note
  (`gbd_relationship_note`). With `fmt="json"`, for client code only, two more columns give the same as codes:
  `gbd_relationship` (`comparable_candidate`, `context_only` or `unresolved`), `gbd_reasons`
  (reason codes separated by `;`, such as `year_outside_coverage`, `broader_pathogen_scope` or
  `measure_unsupported`). The CSV shows the note only. A row whose year is after GBD's last
  year, whose GBD cause or pathogen covers more or less than what was observed, or whose part of a place isn't the
  whole place, is `context_only` and carries no call; a GBD lookup worth reading as background is listed once in
  the new `gbd_context` section, never on a row. Every observed row is still returned.

  Migrating: read columns by name, not by position (`suggested_gbd_call` is still the last column). A client that
  joined rows to GBD on `suggested_gbd_call` alone should join only `comparable_candidate` rows, show
  `context_only` rows as background, and show GBD's figure for an `unresolved` row as unconfirmed, saying what is
  unknown. No GBD cause is yet declared to count the same infections as a condition (a contract's `gbdScope`
  with `scope: same`), so until a maintainer reviews those mappings no row is `comparable_candidate`: an empty join
  is expected, not a finding.
- The C. auris contracts (`cdc_nndss_weekly` 0.6.1, `cdc_nndss_annual_tables` 0.1.1, `cdc_arln_cauris` 0.1.1, patch bumps: `gbdScope` is metadata, #950)
  record, in a new `gbdScope` customProperty and in their limitations, that GBD's Candida spp. is a genus-level
  group broader than C. auris, which was reclassified in 2024 as *Candidozyma auris*, so a GBD Candida figure is
  never a C. auris figure. The sources are GBD 2023's meningitis study, GBD 2019's 85-pathogen study, Liu et al.
  2024 (Persoonia) and NCBI Taxonomy. `validate` fails if a `gbdScope` entry disagrees with the catalog's
  `gbd.causes`.

### Fixed

- `get_aligned_with_gbd` no longer puts a GBD 2023 lookup on a later year's row (a 2025 C. auris count was given a
  2023 Candida spp. call), no longer drops the measure from a pathogen lookup so the connector's default measure
  stood in for case counts, and asks a pathogen lookup for the row's own year.
- The Refine my hypothesis workflow, and the GBD rules in the data conventions, no longer read GBD's uncertainty
  range as a test of reported counts.
