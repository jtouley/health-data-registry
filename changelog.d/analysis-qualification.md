### Changed

- Rates, comparisons and trends now say more about what a figure can and can't support. NREVSS test positivity
  rows say on each row that CDC calls all of its data provisional (#191). The rate tools carry CDC's advice not
  to compare ArboNET's all-cases counts between places or over time, and name the neuroinvasive series beside
  them (#623). A trend of the TB rate for non-Hispanic Asian people is split at 2003, and a comparison across 2002
  and 2003 says the group changed (#824).
- When a publisher prints two figures for one place and year (a label in two views), get_rate names each one,
  and compare_rates and get_trend work each one out on its own rows, instead of using the first (#548).
- check_signal says when its 5-year baseline spans a dated change of case definition or case status (#927). It
  also shows the row on the complete historical periods when the current 4 weeks miss a week, with both rows
  qualified (#308).
- A sum over values the publisher suppresses (Detroit's '<16') now says it is a minimum: "at least N" (#543).
  When running totals are added across years or places, the next table's restated figures are added up beside
  the sum, with their own count of parts that have no number (#545).
- get_series reads WHO's HIV incidence estimates by sex (#495).
