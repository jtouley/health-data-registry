### Fixed

- Provisional rows said they had no status. NCHS marks every 2025-26 row of its weekly percent of deaths
  '(provisional)' and the contract names that column, but every answer row said "the publisher marks no
  provisional or final status". Each row now carries the publisher's own mark, read from the contract's
  `idDimensions.provisionalFlag` (for any dataset, not only NCHS), and a row without it says it is unmarked, never
  final. A total over several rows says how many of them are marked. A publisher's statement for a whole table is
  now declared as `idDimensions.datasetStatus` and quoted on every row (#191): NREVSS test positivity ("All data
  are provisional and subject to change."; contract 0.2.0, re-pull).
- The facts for NREVSS test positivity and NCHS's weekly percent of deaths now carry the same period status, and a
  row's part-year or footnote mark is read first, beside its status, never hidden by it.
