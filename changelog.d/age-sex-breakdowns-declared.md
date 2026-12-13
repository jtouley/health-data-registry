### Added

- `get_series` answers by age group and by sex from rows already loaded but not reachable before:
  - CDC's ABCs case rates: group A strep and meningococcal by age and sex; group B strep and pneumococcal by age
    only, because CDC publishes no sex view of those tables.
  - HAICViz invasive S. aureus and MuGSI (CRE, CRAB) case rates by age and sex. MuGSI has no race view.
  - The three CDC Lyme disease county tables by sex and by age group (0-19, 20+). A group's count adds only the
    cases CDC records in that group, and every such answer says that cases whose sex or age CDC suppressed or
    doesn't know are in no group.
  - NHSN's percent of HAI isolates resistant by sex and by age group (adults, pediatric), each read from its own
    published cell.
  - NCHS's weekly percent of deaths from COVID-19, influenza and RSV by age group, picked with `age_group`.
- An age group asked as "65+" or "65 years old and older" now matches CDC's "≥65 years old".

### Fixed

- A subgroup get_series can't read for a series is now said as "get_series can't read it by sex", never as the
  publisher not publishing it.
- Asking NHSN for sex and age group together is said plainly instead of returning an empty table.
