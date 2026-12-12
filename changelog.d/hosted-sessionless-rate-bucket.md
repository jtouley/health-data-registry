### Changed

- The hosted server gives calls without a conversation (session) id a rate limit of their own
  (`HDR_RATE_SESSIONLESS`, 30 a minute, which must stay below the overall limit), so those calls alone can't use
  up what conversations share, and tells them so in words that never say "this conversation". The number of
  rate-limit buckets kept is now a setting (`HDR_RATE_KEYS`, 10,000, at least 1,000), and the shared buckets are
  never the ones dropped. The rate limits' values now come from `control_plane/limits.yaml` rather than from code.
