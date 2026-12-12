### Added

- `get_series` takes `race_ethnicity` (e.g. "Hispanic"), read like `sex` and `age_group` from the publisher's own
  race and ethnicity rows, under its own labels. A group matches a label only when it is the same words or a
  declared other spelling of the same group: "Black" is never read as "Black, NH". NHANES's race and Hispanic
  origin estimates are the first source declared.

### Fixed

- A source that splits by a subgroup but has no label matching the one asked now lists the labels it has, instead
  of leaving its rows out without a word.
- Asking for two subgroups of a source that keeps both in one column (NHANES sex and age) no longer returns the
  second group's row labelled as both.
