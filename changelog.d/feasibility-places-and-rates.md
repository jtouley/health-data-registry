### Fixed

- `suggest_datasets`: a place the server can't look up no longer turns the whole answer into "unknown". The places
  it can read keep their answers. The place it can't read gets its own feasibility part, with the exact spelling
  to use for a county written without its state ("Wayne County, Michigan"). When two states are named, it shows
  both spellings and chooses neither. A county written with its state, with or without a comma ("Wayne County
  Michigan", "Wayne and Oakland counties, Michigan"), still asks about that state's county (#904).
- `suggest_datasets`: a rate question worded without "rate", such as "per 100,000" or "how common", now names the
  Census population as the denominator, and their words are never read as a condition. The phrasings are their own
  key in `semantic/_question_words.yaml`, so the sources that fit keep their order (#925).
