### Added

- `describe_dataset` says what each figure is and isn't, column by column, where the dataset's contract says so.
  With `fmt="json"` it also names each series' metric, column, unit, filters and time grain, and the metrics its
  subgroup and group answers read, so you can check that two sources count the same thing before comparing them.
