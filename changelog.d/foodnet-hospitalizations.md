### Added

- FoodNet hospitalizations (#604): for each of the nine FoodNet pathogens, the number of patients hospitalized
  among the laboratory-diagnosed infections, all FoodNet sites together, 1996-2024, as CDC published it, beside the
  infections, incidence and deaths. A question needs a hospitalization word ("Campylobacter hospitalizations"), and
  every answer names the FoodNet surveillance sites, never a state or the United States. Site rows still answer
  through `query_sql` and the mart only, each named as that site's catchment, until place keys for a surveillance
  catchment land (#223, then #680). `get_aligned_with_gbd` names the GBD cause for these rows but suggests no GBD
  call: a count of hospitalized patients is not GBD incidence. Contract 0.2.0 (the hospitalized column's meaning is
  now declared, with new checks that hospitalizations and deaths are never negative or above the infections),
  semantic model 0.2.0.

### Changed

- FoodNet on the hosted server (#604): contract 0.2.0 is a schema change, so from the release tag that carries it,
  hosted answers from `cdc_foodnet_annual` (infections, incidence, deaths and hospitalizations) stop until a hub
  release built with 0.2.0 has passed the go-live eval and the release gate. Local servers are unaffected.
