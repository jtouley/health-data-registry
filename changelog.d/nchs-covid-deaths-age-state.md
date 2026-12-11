### Added

- Source `nchs_covid_deaths_age_state`: NCHS's Provisional COVID-19 Deaths by Sex and Age (data.cdc.gov 9bhg-hcku),
  which NCHS stopped updating on 27 September 2023. Deaths involving COVID-19, pneumonia and influenza, and deaths
  from all causes, by state, sex and age group, by month and year from January 2020 to 23 September 2023. Every
  row is kept, NCHS's wider age groups included, and the fact says what each age group is (all ages, one of the
  eleven standard groups, one of NCHS's five wider groups that overlap them, or a label to review). The all-ages
  yearly rows feed get_rate as crude death rates; the age series read the eleven standard groups, so age_adjust
  standardises to the 2000 US population once a population by age group is loaded (#622; until then it says so).
  2023 says it stops at 23 September, age_adjust's answer included. Counts from 1 to 9 stay empty with NCHS's note,
  never zero, and a table NCHS no longer updates never says its figures "may change". Warn rules check that the
  eleven standard groups add up to All Ages, Female plus Male to All Sexes, and the 52 jurisdictions to the United
  States, for every cause.
- Catalog entries can declare `discontinued: {date, statement, source}` with the publisher's own words; every
  answer from such a source then says the publisher stopped updating the table and when. Its page must be on the
  source's own catalogued host.
- compare_rates by group refuses in plain words, with a next step, when the condition is published only as counts
  by that group (a dimension its count series declares): a group's rate needs its own population, and a group's
  count is never divided by everyone's. A comparison whose condition two sources publish under the same name says
  to ask again with source_id.
