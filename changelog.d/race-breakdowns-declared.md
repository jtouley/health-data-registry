### Added

- `get_series(race_ethnicity=...)` now reads the race and ethnicity rows these sources already loaded, each under
  the publisher's own labels and never regrouped across sources: CDC's ABCs (group A and group B strep,
  meningococcal, pneumococcal and Haemophilus influenzae: Black, White, Other, race without ethnicity), HAICViz
  invasive Staphylococcus aureus, NCHS's provisional respiratory deaths as a percent of all deaths, and the four
  adult vaccination coverage sources (adult vaccination, RSV, COVID-19 and FluVaxView). FluVaxView's race rows don't
  say which ages they cover, and the answer says so.
- `get_series(age_group=...)` reads the age groups of the four adult vaccination coverage sources, and
  `get_series(sex=...)` reads WHO's HIV incidence by sex (WHO's codes SEX_FMLE and SEX_MLE, read as women and men).
- The Haemophilus influenzae rates by age, race and sex are read only from rows per 100,000 population, as the
  other ABCs sources are (#833).
