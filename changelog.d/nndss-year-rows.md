### Fixed
- The yearly NNDSS tables keep a row for an area and condition that only the next year's tables print for that year,
  marked `only_in_next_year_table` with the year's own columns empty.
- A condition CDC re-cased between years (Coccidioidomycosis, total and Total) is read as one condition in the yearly
  NNDSS tables and in `compare_publications`, with each table's own label kept and said. `condition_key` in the yearly
  NNDSS tables is now that matching key (capitals, no dots); `condition` is the label as CDC printed it.
- `get_series` and `get_aligned_with_gbd` give a year that only the next year's NNDSS table prints as that table's
  restatement alone, saying the year's own table has no row for it; it is never worked into a rate or trend.
- A condition CDC re-cased between years now finds its restated figure in the next year's table, so an ended year no
  longer reads as a running total (Coccidioidomycosis, total 2024).
- `check_signal` reads its history across a re-cased condition label (Coccidioidomycosis, total and Total), where it
  refused before; two spellings printed for one week are never added.
