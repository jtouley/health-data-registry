### Changed

- The changelog is written in fragments: each change adds its own file in `changelog.d/` instead of a line under
  [Unreleased] in `CHANGELOG.md`, so pull requests no longer conflict over the changelog.
  `make changelog VERSION=X.Y.Z` writes a version's section from them when it is cut.
