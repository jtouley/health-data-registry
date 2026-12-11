### Added

- FoodNet hospitalizations (#604): for each of the nine FoodNet pathogens, the number of patients hospitalized
  among the laboratory-diagnosed infections, all FoodNet sites together, 1996-2024, as CDC published it, beside the
  infections, incidence and deaths. A question needs a hospitalization word ("Campylobacter hospitalizations"), and
  every answer names the FoodNet surveillance sites, never a state or the United States. Site rows still answer
  through `query_sql` and the mart only, each named as that site's catchment, until place keys for a surveillance
  catchment land (#680). Contract 0.2.0 (the hospitalized column's meaning is now declared), semantic model 0.2.0.
