### Added

- `get_series` takes `race_ethnicity` (e.g. "Hispanic"), read like `sex` and `age_group` from the publisher's own
  race and ethnicity rows, under its own labels. A group matches a label only when it is the same words or another
  spelling of the same group listed in the question words: "Black" is never read as "Black, NH", and "Hispanic"
  never as NCHS's narrower "All races, Hispanic, Mexican". NHANES (its race and Hispanic origin estimates) is the
  first source with this breakdown.

### Fixed

- A source that splits by a subgroup but has no label for the group asked now lists the labels it has, with a next
  step, instead of leaving its rows out without a word. The labels are those of the series asked about only.
- Asking for two subgroups of a source whose two breakdowns read one column (NHANES sex and age) no longer returns
  the second group's row labelled as both.
