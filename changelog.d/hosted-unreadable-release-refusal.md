### Fixed

- When the open data release the hosted server reads can't serve a source (the source isn't in it, it hasn't
  passed the go-live checks for the way it is read now, or it was built for another way of reading it),
  suggest_datasets now says so in plain words, giving the same reason get_series gives when asked for the numbers.
  The reason no longer names a release tag.
- get_aligned_with_gbd, like get_series, now declines in plain words with each source's reason when no source
  could be read, instead of returning an empty table. The GBD hand-off is still shown beside it.
