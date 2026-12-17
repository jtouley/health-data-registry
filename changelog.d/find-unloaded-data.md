### Added

- `find_unloaded_data` (ADR 0025): the public data that exists but isn't loaded here yet, from the weekly check of
  CDC's data portal and the maintainer's own list of Michigan sources. For each source: what it is and who publishes
  it, how current it is in the publisher's words ('CDC says "Weekly"; last updated in September 2026'), whether it
  may be the same data as a source already loaded, whether it may hold one row per person (then only its name and
  columns are shown), and an automated screen's rating, labelled as a suggestion not yet reviewed by a person. Codes
  and scores appear only in JSON answers. The Scope my area helper uses it for the parts of a question the loaded
  sources don't cover.
