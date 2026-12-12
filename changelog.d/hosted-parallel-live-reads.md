### Changed

- A question that matches several sources read live from their publishers reads them at the same time (one
  publisher host at a time each, at most `HDR_LIVE_WORKERS`, default 4, at once), so one slow publisher costs one
  read's time, not the sum of all of them. On the hosted server each such read has at most `HDR_LIVE_READ_S`
  (default 90 s) of the answer's time: a publisher slower than that is left out with its own plain reason, and
  the other sources still answer. Both bounds come from `control_plane/limits.yaml`.
