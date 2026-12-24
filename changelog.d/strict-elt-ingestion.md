### Added

- One command fetches any source, `ingest <source>`, and resumes where it stopped if it is interrupted. A crawl that
  is cut off part way no longer starts again from the beginning or fetches the same page twice.
- A record a source sends that cannot be read is listed with the reason, and the source's file is kept as sent, so
  a single malformed row no longer costs the rest of the file.

### Changed

- A source's answers are saved before anything reads them, so a failure while reading them costs no fetch. Earlier,
  one unreadable row part way through could end a run with nothing saved.
- A data check that ran and failed now qualifies an answer instead of holding the data back: the figures are
  returned with the failure described beside them, and the failure opens an issue for the maintainer in the same
  run. Only a check that never ran at all still holds a copy back, which is about this project's own honesty
  rather than deciding for a physician.
- Loading types nothing and drops nothing. A value staging cannot use is flagged and listed in a review queue
  instead of refusing the load, so one unexpected value no longer keeps a whole source out.
- A source that sends one row per person is no longer refused or thrown away when it is loaded. It is kept in
  private storage and flagged, and its rows are not served or published; the copy before it stays.
