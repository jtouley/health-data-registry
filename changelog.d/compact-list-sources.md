### Fixed

- The hosted server no longer refuses an answer for its length: an answer over `HDR_MAX_RESULT_CHARS` is served
  whole, and counted per tool on an hourly "large answers" line beside the content-free usage counters.
  `list_sources` and `list_caveats` with no filter are no longer refused on the hosted server.

### Changed

- `list_sources` is one short row per source: its id, title, agency, years, places, how often it updates, when it
  was last fetched, review, live, its address, where its data is served from, its first raw file's sha256 and its
  version. Each licence is named once in the notes, with the address of any terms that forbid a copy.
  `get_provenance` still gives every file and how to cite the source.
