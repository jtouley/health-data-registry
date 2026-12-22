### Fixed

- The weekly release is no longer held for the tests of the live-only and private-tier models, which a lake build
  leaves out. Any other test with no result still holds the release.
- A quality rule's value that contains the text `{object}` stays a value. Before, it was read as the table's name.

### Changed

- Building a release re-checks that every raw file a snapshot cites still matches its sha256. It also records a
  digest of the tables the build wrote, for that build and dbt run, in the build's manifest. A later build of the
  same inputs that wrote other tables is held.
