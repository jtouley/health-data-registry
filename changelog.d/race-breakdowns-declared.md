### Added

- `get_series(race_ethnicity=...)` now returns the race and ethnicity rows of these sources, each under the
  publisher's own labels and never regrouped across sources: CDC's ABCs (group A and group B strep, meningococcal,
  pneumococcal and Haemophilus influenzae), HAICViz invasive Staphylococcus aureus, NCHS's provisional respiratory
  deaths as a percent of all deaths, and the four adult vaccination coverage sources (adult vaccination, RSV,
  COVID-19 and FluVaxView). Each row says what its group covers where the label alone doesn't: ABCs' and HAICViz's
  race labels don't say whether they count Hispanic patients, HAICViz has no race rows for 2021, FluVaxView's race
  rows don't state their ages, and COVID-19's cover all adults the survey covers.
- The Haemophilus influenzae rates by age, race and sex are read only from rows per 100,000 population, as the
  other ABCs sources are (#833).
- The five ABCs contracts list CDC's race labels (Overall, Black, White, Other races) as a data check, and record
  as an open question that CDC doesn't say whether its race groups count Hispanic patients (#892).
