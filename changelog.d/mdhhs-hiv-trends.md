### Added

- MDHHS's HIV Trends Report tables: new HIV diagnoses in Michigan each year, with MDHHS's own rates, for the state,
  the Detroit metro area, the local health departments, metro areas and cities, and by sex, race, age and
  transmission category. The city of Detroit and the Detroit Health Department's wider area are separate places.
  The 2016-2025 edition answers by default; the 2015-2024 edition is a source of its own, never mixed with it.

### Changed

- When `get_rate` can't work out a rate for a place you asked about, such as a health department's area that Census
  doesn't count, it now names the publisher's own rate for it in a note. The rows and columns stay as they were.
- `get_series` groups the figures it offers by the words to ask with, so a source with many of them names every kind.
- MDHHS's HIV source answers a question about "HIV" with everyone's figures and names its transmission, risk and other
  group figures, instead of returning them all.
