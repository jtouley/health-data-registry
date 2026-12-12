### Added

- COVID-19 variant proportions: the fact table `fct_cdc_covid_variants` marks each row from the newest release for
  its place, period and kind of estimate (`is_newest_release_for_period`), whichever variants that release lists, as
  get_series and the other series tools read it. No row is removed: earlier releases' figures stay in the table
  (#607).
