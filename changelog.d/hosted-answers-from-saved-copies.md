### Changed

- The hosted connector never reads a publisher while you wait. It answers from the registry's saved copy, with the
  date it was read. Where no copy is loaded yet it says so, gives the publisher's page and points to other sources.
- A scheduled job loads a missing copy within a day, and a new release's copies are read before the server
  switches to it.

### Fixed

- `list_sources`, `search_datasets`, `suggest_datasets` and `describe_dataset` on the hosted connector give the read
  date and provenance of a source's saved copy, instead of saying it has not been fetched.
