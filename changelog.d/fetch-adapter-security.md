### Security

- `browser_fetch` now checks redirect chains on all subresource responses (not only documents and captured paths),
  names stray host(s) on `redirect_refused`, checks `Content-Length` before reading response bodies, and validates
  `HDR_HTTPS_PROXY` (preserving IPv6 brackets) through the same parser as `fetch`.
- `private.stored_rows` validates partition names against `_PARTITION`, `private.swap_in` restores an interrupted
  `.old` backup before downloading and preserves the existing cache if renaming fails, and `private.purge` also
  removes leftover `.old` and `.new` hub cache siblings.

### Fixed

- `adapters/xlsx` refuses negative shared-string indices; `adapters/tableau` validates both `paneIndices` and
  `columnIndices` and converts malformed UTF-8, chunk-length, segment, and index shapes into `TableauLayoutError`;
  `adapters/socrata` moves `max_pages` into `SocrataConfig` (default omitted from serialized config), raises
  `SocrataPageLimitError` (`too_many_pages`) when exceeded, and converts malformed JSON/metadata into
  `LayoutError`; `adapters/html` counts text nodes against `MAX_NODES` and memoizes descendant selector matching.
