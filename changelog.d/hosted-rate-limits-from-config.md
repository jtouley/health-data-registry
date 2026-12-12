### Changed

- The hosted server's rate limits (per conversation, without a conversation id, overall, and the number of
  rate-limit buckets kept) now come from `control_plane/limits.yaml`, reviewed by the maintainer, instead of from
  code. Each `HDR_RATE_*` variable still overrides one on a single server.
