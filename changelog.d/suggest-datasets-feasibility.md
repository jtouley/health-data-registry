### Added

- `suggest_datasets` ends with a feasibility line that takes your question part by part: the condition, each
  place, the years, a finer level such as county, and a subgroup such as race. It says which parts are
  answerable, and for the rest whether only some of the years are held, whether no source covers that part,
  whether no source here lists the condition at all, whether a source can't be read here, or whether not enough
  is known yet. None of these is ever given as zero cases. Whether a year is provisional is left to each row of
  `get_series` until the publishers' provisional years are declared (#904).
