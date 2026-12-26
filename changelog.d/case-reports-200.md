### Changed

- PubMed case reports are downloaded 200 at a time, so the whole set is read in far fewer requests. In a
  `find_prior_work` answer, a PubMed row's `metadata_url` is now the record's own PubMed page.
