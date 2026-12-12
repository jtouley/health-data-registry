### Added

- `compare_rates` on two published figures with intervals adds whether the two 95% intervals overlap, labelled
  "not a significance test" (overlapping intervals can still hide a significant difference; the difference's own
  interval says that). `age_adjust` on a condition with counts by age group but no population by age group says
  so and gives each age group's count as published, never added up, and the crude rate for all ages beside them.
  Lyme disease gains an age-group series in each of its three tables (semantic models 0.2.0). A count with no
  Census estimate for its year says which years the loaded estimates cover (from 2020 for the current Census
  table), and every computed rate row names its denominator (count / Census July 1 population).
