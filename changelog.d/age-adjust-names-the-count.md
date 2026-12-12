### Fixed

- `age_adjust` names what a series counts (#759). Its refusals say "counts of deaths" or "counts of hospitalized
  patients" for those series, never "case counts", and its answer gains a `measure` column (cases, deaths or
  hospitalized) saying what the `cases` column holds, as `get_rate`'s answer does. Its Method note says each age
  group's row is "its count over its population", and the notes and refusals that `age_adjust` and the other
  rate tools give beside the publisher's own figures say "counts", not "case counts".
