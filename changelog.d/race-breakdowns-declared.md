### Added

- `get_series(race_ethnicity=...)` now returns the race and ethnicity rows of these sources, each under the
  publisher's own labels and never regrouped across sources: CDC's ABCs (group A and group B strep, meningococcal,
  pneumococcal and Haemophilus influenzae), HAICViz invasive Staphylococcus aureus, NCHS's provisional respiratory
  deaths as a percent of all deaths, and the four adult vaccination coverage sources (adult vaccination, RSV,
  COVID-19 and FluVaxView). Each row says what its group covers where the label alone doesn't: ABCs' race labels
  don't say whether they count Hispanic patients, HAICViz has no race rows for 2021, and FluVaxView's race rows
  don't state their ages.
- `get_series(age_group=...)` returns the age groups of the four adult vaccination coverage sources, under CDC's
  own labels, and `get_series(sex=...)` returns WHO's HIV incidence for women or men (WHO's codes SEX_FMLE and
  SEX_MLE, shown as female and male).
- A breakdown's label can name the group its label stands for (`{group}`, from `label_groups`), and a breakdown's
  note is also said when none of its labels matches the group asked.
- The Haemophilus influenzae rates by age, race and sex are read only from rows per 100,000 population, as the
  other ABCs sources are (#833).
- The five ABCs contracts list CDC's race labels (Overall, Black, White, Other races) as a data check, and record
  as an open question that CDC doesn't say whether its race groups count Hispanic patients (#892).
- In the RSV and adult vaccination race rows, the group's name comes right after the age group, before the long
  method aside; an adult vaccination age group keeps the series' dose, such as Tetanus' "(Td or Tdap)" (#893).
- `get_series(age_group="18+")` returns COVID-19 coverage for all adults, CDC's Overall "18+ years" row, instead
  of saying no age group matches; a question that asks for race and an age group from the same column now lists
  each one's groups (#893).
