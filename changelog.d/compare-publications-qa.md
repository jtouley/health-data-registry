### Added

- An optional network check (`tests/integration/test_live_nndss_table2d_reconcile.py`, marker `network`) reconciles
  CDC's three printings of 2023 clinical *C. auris*: the 2023 and 2024 week-52 weekly tables and the finalized annual
  Table 2d. It reconciles them area by area, with the registry's own matching rules, and checks structure only,
  never that the printings agree. [docs/dev/publication-revisions.md](../docs/dev/publication-revisions.md) is the QA
  procedure that compares `compare_publications`' answer with the check's output (#903).
- [docs/tools.md](../docs/tools.md#compare_publications) describes `compare_publications`, with a worked example
  for physicians (#903).
