### Added

- The access audit's first slice (#908), for maintainers only: a data dictionary and reviewer worksheet
  (`docs/dev/access-audit.md`) and an offline report, `health-data-registry access-audit`, that keeps policy
  exclusions, refusals, browser-only tables, parse failures, suppression, wrong places and successes apart. It
  fetches nothing and adds nothing to the MCP server. Each fetch-log error row now carries its refusal code.
