# Changelog fragments

Each change that users would notice adds one file here instead of editing `CHANGELOG.md`. Two pull requests then
never edit the same file, so they don't conflict over the changelog.

Name the file after the change: `changelog.d/<short-name>.md`, in lowercase letters, digits and hyphens (for
example `changelog.d/hosted-rate-limits.md`). Write one or more sections, each a heading from Keep a Changelog
followed by its entries:

```markdown
### Fixed

- The hosted server answers a dropped connection in plain words instead of an empty reply.
```

- Sections: `### Security`, `### Added`, `### Changed`, `### Deprecated`, `### Removed` or `### Fixed`.
- Each entry starts with `- `; a longer entry continues on lines indented by two spaces (not a tab), also after
  a blank line for a second paragraph.
- Nothing else goes in the file: no other heading and no text outside an entry.
- Commit the file: `make changelog` releases only fragments git tracks.

`make changelog-preview` prints the unreleased changes together. `scripts/changelog.py check` checks every fragment
and runs as a pre-commit hook and in CI. When a version is cut, `make changelog VERSION=X.Y.Z` writes its
`## [X.Y.Z]` section into `CHANGELOG.md` from these files and deletes them, in the release pull request
([docs/dev/distribution.md](../docs/dev/distribution.md)).
