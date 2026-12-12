### Fixed

- `list_sources` with no filter works on the hosted server again: each source is one short row (its id, title,
  agency, years, places, how often it updates, when it was last fetched, review, live and its address), and each
  licence is named once in the notes, with the address of any terms that forbid a copy. `get_provenance` still
  gives a source's files, their sha256, its version and how to cite it.
- `list_caveats` with no source or condition lists one row per source with how many caveats of each kind it has;
  asking with a `source_id` or a `condition` gives each caveat in full, as before.
- An answer too long for one hosted reply is now described as the whole answer being too long, not one row, with
  the filters to narrow it and `describe_dataset` as next steps.
