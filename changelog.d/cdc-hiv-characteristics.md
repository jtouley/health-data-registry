### Added

- New sources, draft (contracts not yet reviewed): `cdc_hiv_diagnoses_characteristics` and
  `cdc_hiv_prevalence_characteristics`. They hold HIV diagnoses and persons living with diagnosed HIV in the
  United States, 2020 to 2024, by sex, age group, race/ethnicity, transmission category and region. Each figure
  is a count with CDC's rate per 100,000, from Tables 1a and 12a of CDC's NHSS data release workbook.
  `get_series` answers a question about women, men, an age group or a race/ethnicity group (such as Hispanic/Latino or Black/African American) from CDC's own rows (`sex`, `age_group`, `race_ethnicity`), and
  five years give `get_trend` a trend to fit. CDC's categories, subtotals and Total are kept exactly as printed,
  and are never added together. Prevalence answers only a question about prevalence or people living with HIV.
  Each mart row carries CDC's caution on counts under 12 and CDC's note on 2020 (COVID-19).
- The `wide_to_long` staging step can put one part of each key in a column of its own (`key_part`): the year
  `2020` of the printed key `2020 (COVID-19 pandemic)a`, which is kept as printed beside it.
