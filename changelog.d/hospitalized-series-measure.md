### Added

- A series measure for counts of hospitalized patients (#699): `get_series(measure="hospitalized")`, and the rate,
  comparison and trend tools read it as they read deaths. Its rate is said to be a rate of hospitalized patients,
  never a case rate or an admission rate, and `get_aligned_with_gbd` suggests no GBD call for it and says why: GBD
  publishes no hospitalization measure. Questions using "hospitalized", "hospitalization" or "inpatient" ask for it;
  "admissions" does not, since a count of admissions is not a count of hospitalized patients.

### Changed

- FoodNet's hospitalization series are now measure `hospitalized` under each pathogen's own condition, as its
  deaths are, so answer rows say `hospitalized`, not `cases`. The repeated GBD keys and the repeated 2024
  Campylobacter footnote are gone. A FoodNet question about incidence, a rate or FoodNet itself now opens the
  hospitalized series beside the infections, incidence and deaths. The 0.2.0 condition names ("Campylobacter
  hospitalizations (FoodNet)") are gone: passed as a condition with no measure, such a name now opens all four
  series of the pathogen, so pass `measure="hospitalized"` to get the hospitalized rows alone. Contract
  `cdc_foodnet_annual` 0.3.0: from the tag that carries it, hosted answers from `cdc_foodnet_annual` stop until a
  hub release built with 0.3.0 has passed the go-live eval and the release gate.
