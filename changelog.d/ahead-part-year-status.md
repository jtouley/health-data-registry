### Fixed

- A trend no longer reads part of a year as a whole year. HIV diagnoses in Michigan for 2018-2026 looked like a fall
  of 3.8% a year because 2026 ran only through June; the trend now stops at 2025 (0.2% a year) and shows the 2026
  count so far beside it. This holds for every source: a year that had not ended when its figures were fetched, or
  that the publisher says stops part way, is never fitted, whatever `include_provisional` says (#594).
