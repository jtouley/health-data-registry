### Fixed

- A rate computed from a count of some ages only is divided by the population of those ages (#817). CDC's HIV
  diagnoses (the AHEAD sources, and AtlasPlus once it lands) count people aged 13 and over, but `get_rate`,
  `compare_rates` and `get_trend` divided them by the whole population, so their rates were too low. A semantic
  model now declares the ages a count covers (`ages`), and the Census population by age gains the population aged
  13 and over, by state and for the nation. Where no population of those ages is loaded for the place and year
  (counties, Puerto Rico, or years before 2020), the rate is still given, divided by the whole population, and the
  answer says so, and that the rate is lower than the rate among those ages. A comparison says when its two rates
  had different denominators and gives the same comparison with both on the whole population beside it, and a
  trend never mixes the two.
