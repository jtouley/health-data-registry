### Fixed

- The hosted server no longer refuses an answer for its length: an answer over `HDR_MAX_RESULT_CHARS` is served
  whole, and only counted as large (`answered+large`) in the content-free usage counters. `list_sources` and
  `list_caveats` with no filter work on the hosted server again.

### Changed

- `list_sources` is one short row per source: its id, title, agency, years, places, how often it updates, when it
  was last fetched, review, live, its address, its first raw file's sha256 and its version. Each licence is named
  once in the notes, with the address of any terms that forbid a copy. `get_provenance` still gives every file and
  how to cite the source.
