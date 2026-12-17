### Added

- `compare_publications(worksheet=true)` adds a review worksheet for a person to read. It gives the scope and the
  pairing rules, then the publisher's national row, shown separately. For the areas with a number in both tables it
  gives up, down and unchanged counts, the typical change, the total size of the changes ("a size of revision, not
  a count of patients affected"), the largest changes, and ranks with stated ties. It repeats the same figures with
  each area left out in turn, and with any cutoff you give in `drop_largest`. Areas that are unpaired, flagged or
  newly numeric are kept apart. It closes with what the data cannot establish and a next step. It works out no
  percentage and concludes nothing (#909).
