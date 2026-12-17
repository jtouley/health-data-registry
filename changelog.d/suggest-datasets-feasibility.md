### Added

- `suggest_datasets` says in plain words how much of your question public data here can answer: the best
  available answer and where to get it, then the one or two gaps that change how you'd read it, such as "No public
  source here breaks C. auris (clinical cases) down by county; CDC NNDSS Weekly Data's figure for Michigan as a
  whole is the closest: use get_series for Michigan." A gap is never given as zero cases (#904).

### Fixed

- `suggest_datasets` no longer says the registry has no data for a condition it lists, and gives one next step for
  a gap instead of two that disagree.
