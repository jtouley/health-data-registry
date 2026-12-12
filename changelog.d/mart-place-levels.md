### Added

- Each row of the TB-by-reporting-area and NNDSS weekly and yearly facts now says what kind of place it is
  (`place_level`: nation, census division, state, part of a state, city, territory, and so on), read only from
  the publisher's own table: CDC's United States row, its footnote 1 list of territories and freely associated
  states, the partial-place notes, and, for NNDSS, the heading row CDC prints each state or territory under (a new
  `printedUnder` declaration on the source contract, with a warning when its row order stops being 11 digits).
  A row whose kind can't be read keeps its row and says why. Every fact that declares a place level gets a build
  warning when one place key is read at two levels, or at a level on some rows and none on others. The data tools
  don't read `place_level` yet, so a comparison through them doesn't check it (#462).
