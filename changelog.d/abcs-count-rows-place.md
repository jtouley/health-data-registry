### Fixed

- In the five ABCs marts (pneumococcal, group A and B strep, H. influenzae, meningococcal), a count of cases,
  deaths or survivals no longer names the ABCs surveillance areas as its place. Its `place` now reads "ABCs
  surveillance areas or the United States (CDC does not say which)", and its `place_level` "pooled surveillance
  sites or the nation (CDC does not say which)", as its `coverage_note` and the semantic models already say (#703).
  Meningococcal's NNDSS Total cases row reads "not stated (a count CDC labels NNDSS)" in both columns. Rates,
  shares and numbers of isolates still name the ABCs surveillance areas. A row of a kind the coverage note does not
  yet describe reads "not stated", pointing to `coverage_note`, and a warning test counts such rows.
