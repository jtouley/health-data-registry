### Security

- `browser_fetch` now checks redirect chains on all subresource responses (not only documents and captured paths),
  checks `Content-Length` before reading response bodies, and validates `HDR_HTTPS_PROXY` through the same parser
  as `fetch`.
- `private.stored_rows` validates partition names against `_PARTITION`, and `private.swap_in` preserves the
  existing cache if renaming the new download fails.

### Fixed

- `adapters/xlsx` and `adapters/tableau` now refuse negative shared-string and column indices instead of indexing
  from the end of the list; `adapters/tableau` and `adapters/socrata` convert malformed UTF-8/JSON/layout errors
  into layout errors and `adapters/socrata` caps unbounded pagination; `adapters/html` counts text nodes against
  `MAX_NODES` and memoizes descendant selector matching.
