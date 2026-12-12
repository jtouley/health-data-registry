### Added

- `compare_rates` on two published figures with intervals adds whether the two 95% intervals overlap, labelled
  "not a significance test" (overlapping intervals can still hide a significant difference; the difference's own
  interval says that). Lyme disease gains an age-group series in each of its three tables (semantic models
  0.2.0). A count with no Census estimate for its year says which years the loaded estimates cover (from 2020 for
  the current Census table), and every computed rate row names its denominator (count / Census July 1
  population).

### Changed

- `age_adjust` no longer refuses counts by age group it can't age-adjust (ADR 0018). Whenever no age-adjusted rate
  can be computed from them, it shows each age group's count as published, never added up, and the crude rate for
  all ages beside them, every count over the whole population and not age-adjusted. Its first note says which of
  three reasons applies, with the next step where there is one: no source lists population by age group; none is
  loaded for the place and year (the hub's own reason and next step included); or the age groups don't match the
  2000 US standard population's 11 or 19 groups. The refusals `age_groups_mismatch` and `no_population_by_age`
  are no longer given by `age_adjust`; a suppressed age group and a year with no counts by age are still refused.
