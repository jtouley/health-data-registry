### Added

- `find_prior_work` now says, for each conference, which years it searched, how many abstracts matched and which
  years the index doesn't hold (#907). With no years asked, it checks against the years the catalog lists. When any
  part went unsearched, the answer says a study missing from the list may still exist. A search with no match says
  it doesn't show the topic is unstudied, and the "Check it's new" step never calls a question new when part of the
  index wasn't searched. In JSON, `search_outcome` and `search_coverage` carry the same record for a client's
  search log.
