### Added

- One-click install: the first step of "Start in Claude" in the README and of the setup guide is a link that opens
  Claude's Add custom connector window with the name and the hosted address filled in, plus a link for a Team or
  Enterprise owner to add it for the whole organisation. Pasting the address by hand stays as the next step.
  `make docs` writes both links from `HDR_PUBLIC_URL`.
- Every tool has a plain-words title (for example "Get a rate per 100,000"), as Claude's Connectors Directory
  requires.
- `docs/dev/directory-submission.md`: the maintainer's checklist for submitting the hosted server to Claude's
  Connectors Directory.

### Fixed

- The hosted server answers a failure inside its MCP app, outside any tool, in plain words instead of a bare
  "Internal Server Error".
