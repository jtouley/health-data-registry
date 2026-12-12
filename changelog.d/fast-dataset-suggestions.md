### Fixed

- Suggesting datasets for a long question is about ten times faster. The registry-wide reading of the question's
  condition words is done once per question, not once per source, so the time no longer grows with the square
  of the catalog's size.
