### Fixed

- A question about childhood vaccination was answered with teen or adult coverage and no warning, or with
  nothing when an age word sat beside a vaccine name. Coverage series now declare the ages they cover.
  `get_series` still returns the figure and says in plain words which ages it is of; `suggest_datasets` says
  the same. A bare vaccination question still names no vaccine and gets no coverage series (#204).
