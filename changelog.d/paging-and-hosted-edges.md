### Fixed

- `query_sql` pages of a UNION, INTERSECT or EXCEPT over `SELECT *` now come in one fixed order, so a later page
  no longer asks you to start again from page 1 because tied rows came back in a different order.
- The hosted server answers "busy, try again in a minute" when too many slow hub downloads are still running after
  their questions timed out, instead of starting yet another one.

### Changed

- `serve --http` on an address other machines can reach logs a warning at start when `HDR_SIGNING_KEY` is unset,
  since page pins then stop working after every restart.
