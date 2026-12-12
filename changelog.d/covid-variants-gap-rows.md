### Changed

- COVID-19 variant proportions: a period where CDC's newest release no longer lists a variant on its own (it now
  counts it under its parent or Other) now comes back as a row with no figure that says so, instead of being left
  out of the series (#606). get_rate, compare_rates and get_trend give that row the same reason.
