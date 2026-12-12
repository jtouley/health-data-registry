### Changed

- The hosted server gives calls without a conversation (session) id a rate limit of their own
  (`HDR_RATE_SESSIONLESS`, 60 a minute), so a flood of them can't use up what conversations share, and tells
  them so without saying "this conversation". The number of rate-limit buckets kept is now a setting
  (`HDR_RATE_KEYS`, 10,000), and the shared buckets are never the ones dropped.
