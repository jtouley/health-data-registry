### Added

- `describe_dataset` gives, column by column, what a figure is and what it isn't, where the dataset's contract says
  so. With `fmt="json"` it also names, for each series, the metric, column, unit, filters and time grain it reads,
  so two sources can be checked for counting the same thing before they are compared.
