### Added

- The weekly dataset discovery job can retry a busy catalog page (429 or 503) instead of dropping that portal for
  the week (#946). It retries only when `control_plane/discovery.yaml` names both `catalog_api.max_retries` and
  `catalog_api.max_wait_seconds`, waits as the page's Retry-After asks, and never waits longer than the config
  allows or past the run's minutes. Without the two keys nothing changes.
