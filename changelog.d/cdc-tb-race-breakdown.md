### Changed

- `cdc_tb_race_ethnicity` reads race and ethnicity through `get_series`' `race_ethnicity` argument, the way
  `cdc_tb_age_group` reads age groups: "TB in non-Hispanic Black people" gets CDC's count for that group, named in
  plain words with CDC's footnotes said in words ("non-Hispanic Asian (Pacific Islander persons included
  1993-2002)"). A plain TB question now also gets this table's own printed 'Total cases', never a sum of the groups.
  CDC prints no all-groups rate, so each group's rate is still its own series, returned side by side for a question
  that names race or ethnicity ("TB rate by race"); the per-group count series the breakdown replaces are gone.
  CDC's labels and its '--' (data not available) are kept as printed, never zero.

### Fixed

- A source's series that is already one group's own figure (CDC's TB rate for one race and ethnicity group or one
  age group) is no longer said to be "not published by race and ethnicity" when `get_series` is asked for a group.
  The asked group's own published rate is now returned beside its count ("TB in people 65 and older" gets CDC's
  rate for that age group too), and the answer says how to see the other groups side by side. The all-groups
  'Total cases' row is no longer listed as one of the groups a source has.
