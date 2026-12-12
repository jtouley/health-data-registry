### Fixed

- `age_adjust` and `check_signal` now say when a figure counts deaths or hospitalized patients rather than cases, as
  `get_rate`, `compare_rates` and `get_trend` already did (#753). An age-adjusted rate of deaths is named a death
  rate, and one of hospitalized patients a rate of hospitalized patients, never a case rate. A signal on such a
  series means more or fewer deaths or hospitalized patients than usual for those weeks, not more cases.
