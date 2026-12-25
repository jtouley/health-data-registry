### Changed

- Comparisons and trends now say more about what a figure can and can't support. A trend of the TB rate for
  non-Hispanic Asian people is split at 2003, and a comparison across 2002 and 2003 says the group changed (#824).
  CDC's age and race TB tables print the same national total, and an answer that shows both now says so, or says
  that the copies read differ (#882).
- When counts for one place and year are printed twice under a breakdown, compare_rates and get_trend work each
  one out on its own rows, instead of using the first (#548). Figures under different breakdowns are named, and
  two that nothing printed tells apart are not picked between.
- check_signal says when its 5-year baseline spans a dated change of case definition or case status (#927). It
  also shows the row on the complete historical periods when the current 4 weeks miss a week, with both rows
  qualified (#308).
- A sum over values the publisher suppresses (Detroit's '<16') now says it is a minimum: "at least N" (#543).
  When running totals are added across years or places, the next table's restated figures are added up beside
  the sum, with their own count of parts that have no number or cover only part of their year (#545).
