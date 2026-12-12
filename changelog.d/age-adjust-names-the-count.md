### Fixed

- `age_adjust` names what a series counts (#759). Its refusals say "counts of deaths" or "counts of hospitalized
  patients" for those series, never "case counts", and its answer gains a `measure` column (cases, deaths or
  hospitalized), as `get_rate`'s has, saying what the `cases` column holds.
