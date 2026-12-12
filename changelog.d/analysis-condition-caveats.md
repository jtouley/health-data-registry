### Changed

- `get_rate`, `compare_rates`, `get_trend`, `age_adjust` and `check_signal` now carry the caveats about the
  condition they answer for, beside its figures, as `get_series` does (#763). A C. auris clinical rate from NNDSS
  weekly now says what CDC does and doesn't say about the 2022 restatement. The general caveats these tools carry
  are unchanged: none for answers from counts, and the first three for answers from a publisher's own rates.
