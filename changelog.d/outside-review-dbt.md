### Fixed

- A year's flag meaning and place note now come from the same week as the figure; an unflagged week no longer shows
  an earlier week's meaning.
- A release is now held when a source's own "one row per ..." check finds a repeated key, as it is for a repeated
  primary key, so a figure counted twice is not served.
- A data check whose query returns nothing is now reported as not run in the release build, not as passed.
- A weekly release that matches one already published is no longer published again as a correction.
