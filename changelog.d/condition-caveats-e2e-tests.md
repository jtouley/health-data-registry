### Added

- End-to-end tests for #763's condition caveats in `get_rate`, `compare_rates` (two places and two years),
  `get_trend`, `age_adjust` and `check_signal`, from counts and from a publisher's own rates (#805). Each answer
  carries its condition's caveats and never another condition's.
