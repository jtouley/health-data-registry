### Changed

- A question about a condition's figures over time reads its private stores at the same time on the hosted server, so
  a first question after a quiet spell waits less.

### Fixed

- A question in flight while the hosted server is redeployed or restarted is now given time to finish, instead of
  coming back empty.
