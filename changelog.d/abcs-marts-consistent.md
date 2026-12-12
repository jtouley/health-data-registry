### Fixed

- The ABCs pneumococcal mart no longer calls its rounded numbers of cases, deaths and survivals "not a national
  estimate". CDC's dataset description says ABCs reports describe estimated numbers in the United States, so those
  rows now say it isn't stated whether a count is for the surveillance areas or CDC's US estimate (#683). The
  catalog caveats and the case and death series say the same.
- Its shares labelled Percent, published between 0 and 1, are read as shares, not as percents, so 0.25 is never
  shown as 0.25%.
- All five ABCs marts (pneumococcal, group A and B strep, H. influenzae, meningococcal) now have the same
  `unit_note` column. It says on each row CDC labels Percent that the value is published from 0 to 1 and shown as
  sent (#692).
