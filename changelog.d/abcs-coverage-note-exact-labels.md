### Fixed

- The five ABCs marts (pneumococcal, group A and B strep, H. influenzae, meningococcal) now choose a row's
  `coverage_note` from CDC's exact labels: a number of isolates only where a Counts row sits in a Number of isolates
  view or stratum (group A and B strep and pneumococcal), and a rate only where the unit is Per 100,000 population. A
  row in a topic, view or unit CDC adds later gets a neutral note pointing to its own labels, and a warning test counts
  such rows, instead of being called a rate or a number of isolates (#705).
