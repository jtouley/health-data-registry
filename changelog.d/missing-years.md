### Fixed

- When the years you ask about include one that a source has no row for in that place (Lyme disease in Michigan,
  2022), `get_series`, `get_rate` and `get_trend` now say so: "CDC's file has no figure for Michigan for 2022." A
  trend fitted across such a gap says which years it used. The note names the series, and says when it is about
  one group's figures.
