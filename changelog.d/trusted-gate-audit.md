### Changed

- The Trusted gate is simpler (the gate audit, the maintainer's decision of 20 Dec 2026). It no longer counts tests,
  CI time budgets or mutation jobs. An allowlist entry lands with the change that needs it, and the gate's summary
  lists every entry a change adds. In `tests/`, a `noqa` or type-ignore that names its code passes. Skips are found
  in the code itself, so a string that mentions one is not a skip. The hook-bypass rule no longer reads prose. Its
  own files are now just `ratchet.py` and `trusted-gate.yml`, and tests may change with them.
