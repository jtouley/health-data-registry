### Added

- Published case reports of infections of the heart, heart valves and large vessels, from PubMed, found by
  `find_prior_work` beside the conference abstracts. Each result says whether it is a published case report or a
  meeting abstract. A retracted report is always said to be retracted.

### Changed

- `find_prior_work` also finds a condition of several words when an abstract or report holds all of them apart or in
  another order. Those holding the words as written come first, and the answer says which is which.
- A literature question to `suggest_datasets` now gives the `find_prior_work` call to run and a short PubMed search
  made of the clinical words only.

### Fixed

- A private store row holding a Unicode line separator is read as one row, not two broken ones.
- A private store that holds nothing yet (CROI's, until a first year has been read in full) is now said to be
  empty, not unreachable.
