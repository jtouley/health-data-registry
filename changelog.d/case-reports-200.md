### Changed

- PubMed case reports are downloaded 200 at a time, so the whole set is read in far fewer requests. In a
  `find_prior_work` answer, each batch request is listed once beside its hash instead of on every PubMed row;
  a row's link is the record's own PubMed page.
- A case report's original-language title and the other abstracts PubMed holds are kept and searched. Where there
  is no English title or main abstract, that one is shown and said to be what it is.
- A published expression of concern or correction is said beside the record type, as a retraction is.

### Fixed

- A power, index or fraction written as a formula is no longer run into one number (10^5 could read 105).
