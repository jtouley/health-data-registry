### Added

- `get_rate` takes `sex`, `age_group` and `race_ethnicity`. For a source that publishes its own rate, percent or
  estimate by group, it returns that group's own figure under the publisher's label, matched as `get_series`
  matches it. A source without the group lists the groups it has, with a next step. Case counts get no rate per
  group: the answer says that a group's rate needs that group's own population and points to `get_series` for the
  group's count.
- `compare_rates(group_by=...)` compares two groups wherever a semantic model declares a breakdown, not only where
  a series names a group metric. `group_by` is `sex`, `age_group` or `race_ethnicity`, or the breakdown's own
  column where only one breakdown reads it. `group` and `other_group` are matched to the publisher's own labels
  (e.g. "women" and "men" to CDC's "Female" and "Male"). A group that names the same label on both sides is never
  compared with itself.
  Words that name more than one of the publisher's groups compare nothing: the answer lists the labels to ask with.
- On the command line, `get-rate` takes `--sex`, `--age-group` and `--race-ethnicity`, and `compare-rates` takes
  `--group-by`, `--group` and `--other-group`.
