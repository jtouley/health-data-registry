### Added

- `compare_publications` now shows CDC's finalized annual figure (NNDSS annual Table 2) beside both weekly
  printings for a whole-year comparison, with the change from each where both are numbers, in numbers and in
  words, and the finalized table's own source and fetch time. A weekly figure that equals the finalized one is still
  a provisional weekly figure. Areas are matched only by place, by the declared part of a place, or by a reviewed
  link between the two tables' names; finalized rows left unmatched are named in the answer. For now this covers
  clinical C. auris in 2023, the one condition and year the registry holds (#903, #11).

### Changed

- `compare_publications` gains nine columns, from `final_table` to `final_retrieved_at`, before `source_id` and
  `retrieved_at`, so those two move nine places to the right in CSV.
