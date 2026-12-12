### Fixed

- `get_series` pinned to one source no longer says that source "counts no cases" when its own case counts are
  among the rows answered (#818). A source's gated series (deaths, prevalence) no longer trigger that pointer
  when its ungated diagnoses series answered too.
- A subgroup asked for (sex, age group, or race and ethnicity) is now matched against the labels of the series' own rows,
  not every row of the table (#818). The labels are read under the series' metric filters. A housing question
  for transgender women, whose survey rows publish no such group, now says the group isn't published for that
  series and lists its own labels. Before, it borrowed a label from the table's other series and then said no
  row matched the place.
