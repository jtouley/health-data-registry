---
paths:
  - "tests/**"
---

# Tests

`make sprawl`:

No new test-to-test imports, duplicate fixture names, dead code, dead fixtures or copy-paste, against
`.sprawl-baseline.json` and `.jscpd-baseline.json`; hooks and CI run the same checks. Shared test setup goes in a
`tests/*_helpers.py` module, not a `test_*.py`. After fixing a finding, `make sprawl-update` (only drops entries);
adding debt or changing the checks' settings takes `make sprawl-accept-new`, said why in the PR.
