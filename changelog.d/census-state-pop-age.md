### Added

- Source `census_state_pop_age`: the Census Bureau's Vintage 2025 resident population of each state on July 1,
  2020-2025, by single year of age, sex, race and Hispanic origin (SC-EST2025-ALLDATA6 on www2.census.gov, no key),
  a denominator only (hard rule 11). It serves the population of a state and of the nation in the 2000 US standard
  population's 11 age groups, so `age_adjust` now finds a population by age group for any source of case or death
  counts in those groups. The resident population was chosen over the civilian one because it reproduced NCHS's
  published death rates (59 of 59 cells for January 2021 within rounding on Vintage 2021, against 54 of 59 for the
  civilian population; issue 622). With it come `valueBands`, a contract property that groups a whole-number column
  (single years of age) into named groups without changing a stored value, the mart `dim_census_state_pop_age`, and
  a row-guard fix: a column whose whole name is a population estimate (POPESTIMATE, Population) counts as a count
  of people only when it holds numbers, so "Population Type" or a text "Population" column in a line list never
  passes as one. valueBands groups must be contiguous; a value in no group is labelled "not in a declared group",
  a filter on a banded column takes only its group labels, and a running total refuses a banded column.
- `age_adjust` also gives each age group's crude rate with an exact Poisson 95% interval, and the crude rate's
  interval for all ages, beside the age-adjusted rate. Where no population by age is loaded for the place or year,
  it says so (`no_population_by_age`) rather than that the age groups don't match.
