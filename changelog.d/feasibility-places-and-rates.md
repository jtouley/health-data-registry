### Fixed

- `suggest_datasets`: a place the server can't look up no longer turns the whole answer into "unknown". The places
  it can read keep their answers. The place it can't read gets its own feasibility part, with the exact spelling
  to use for a county written without its state ("Wayne County, Michigan"). When two states are named, it shows
  both spellings and chooses neither. A county written with its state, with or without a comma ("Wayne County
  Michigan", "Wayne and Oakland counties, Michigan"), still asks about that state's county (#904).
- `suggest_datasets`: a rate question worded without "rate", such as "per 100,000" or "how common", now names the
  Census population as the denominator, and their words are never read as a condition. The phrasings are their own
  key in `semantic/_question_words.yaml`, so the sources that fit keep their order (#925).
- `suggest_datasets`: a rate asked per something other than people, such as "per 100,000 live births", is no longer
  offered a Census population as its denominator, and "live births" is no longer read as a condition. The bases come
  from the units the semantic models declare, and the words for people from `people_words` in
  `semantic/_question_words.yaml` (#1067).

### Changed

- The research index's column roles (the abstract text with its tier and licence, the PubMed ids, the attribution
  fields and each enriching API's provenance columns) are declared in each conference's catalog entry
  (`research_columns`) and read by the harvester and the publish checks, no longer written in code. The registry
  checks at load that every column named is one the contract declares (#1066).
