### Added

- COVID-19 variant proportions: the fact table `fct_cdc_covid_variants` marks each row that comes from the newest
  release for its place, period and kind of estimate (`is_newest_release_for_period`), chosen across every variant
  as the series tools choose it. No row is removed: earlier releases' figures stay in the table (#607).
