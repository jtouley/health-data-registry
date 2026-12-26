### Fixed

- Comparing a publisher's own rates, percents or estimates: where a place and year has more than one figure under a
  breakdown, `compare_rates` now compares each set on its own rows (it returned no figures). Two sides that carry
  different breakdown values are named by them, and the answer says they differ (#548).
