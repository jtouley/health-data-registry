### Added

- `compare_publications(worksheet=true)` adds a review worksheet. It sets out the scope and pairing rules and what
  each printing counts. It shows the publisher's national row separately. For the areas with a number in both
  tables it gives the up, down and unchanged counts and the median change. It also gives the total size of the
  changes, labelled "a size of revision, not a count of patients". All changes are listed by size, and areas are
  ranked by case count in each table, with ties stated. The same figures are repeated with each area left out in
  turn. `drop_largest` (for example `[1, 3]`) also shows them without the 1 and the 3 areas with the largest
  changes. Areas that are unpaired, flagged or newly numeric are kept apart. It ends with what the data cannot
  establish and a next step. It works out no percentage and concludes nothing. A long answer carries it on page 1
  only (#909).
