### Changed

- The weekly refresh reads each publisher's sources in one job, one after the other, instead of queueing a job for
  each. A source that fails still costs only itself.
