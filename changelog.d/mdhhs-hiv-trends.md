### Added

- MDHHS's HIV Trends Report tables: new HIV diagnoses in Michigan each year, with MDHHS's own rates, for the state,
  the Detroit metro area, the local health departments, metro areas and cities, and by sex, race, age and
  transmission category. The city of Detroit and the Detroit Health Department's wider area are separate places.
  The 2016-2025 edition answers by default; the 2015-2024 edition is a source of its own, never mixed with it.

### Changed

- When you name a source and one of its series is exactly the condition you asked for, `get_series` returns that
  series and names the source's others, instead of returning them all.
- `get_rate` gives the publisher's own rate when no rate can be worked out from Census populations, as for a health
  department's area that Census doesn't count.
