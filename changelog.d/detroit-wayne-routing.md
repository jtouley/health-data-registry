### Fixed

- `suggest_datasets` no longer rules out a source because the question also names a place at a level the source
  doesn't report. For "Legionella, syphilis and hepatitis C cases in Detroit and Wayne County, 2014-2024", the
  Detroit Health Department's annual source was a "no" ("not county"). It is now listed as may-answer, saying it
  goes down to city and state only, so it may answer for some of the places asked and not others.
