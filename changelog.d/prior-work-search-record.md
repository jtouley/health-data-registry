### Added

- `find_prior_work` now says what it searched and what it found (#907). `search_outcome` is `found` or
  `none_matched`, with `_coverage_partial` added when a year asked for isn't in the index or a conference's store
  couldn't be read. Each `search_coverage` line gives one conference's matching abstracts, years searched and years
  missing. An answer with no match says that this is not evidence the topic is unstudied, and the "Check it's new"
  step never calls a question new on partial coverage.
