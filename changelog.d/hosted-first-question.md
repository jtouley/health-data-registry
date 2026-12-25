### Changed

- The hosted server reads a question's private stores at the same time, so a first question after a quiet spell
  waits less.

### Fixed

- A question in flight while the hosted server is redeployed or restarted is answered, not returned empty.
