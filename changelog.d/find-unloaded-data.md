### Added

- `find_unloaded_data` (ADR 0025): what public data exists that isn't loaded here yet, from the weekly discovery
  run of CDC's data portal and the maintainer's index of Michigan sources. Each source comes with the publisher's
  own description, when its data was last updated and how current that is, the update frequency the publisher
  states, whether it may be the same data as a loaded source, and an automated screen's suggestion of how useful it
  is, labelled as a suggestion. A source that may hold one row per person is listed by name and column names only.
  The Scope my area helper uses it for the parts of a question the loaded sources don't cover.
