### Fixed
- The yearly NNDSS tables keep a row for an area and condition that only the next year's tables print for that year,
  marked `only_in_next_year_table` with the year's own columns empty.
- A condition CDC re-cased between years (Coccidioidomycosis, total and Total) is read as one condition in the yearly
  NNDSS tables and in `compare_publications`, with each table's own label kept and said. `condition_key` in the yearly
  NNDSS tables is now that matching key (capitals, no dots); `condition` is the label as CDC printed it.
