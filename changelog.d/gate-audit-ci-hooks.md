### Removed

- CI time budgets: `ci/budgets.yml`, its "Budgets only tighten" step, its commit hook and its tests (the gate
  audit, the maintainer's decision of 20 Dec 2026). The nightly CI time run still flags a job that got slower,
  judged against main's own last 20 green runs, and fails no CI run.
- The merge-queue machinery: CI no longer narrows a pull request's run, so every run runs everything with the
  coverage floor; `scripts/merge_queue.py`, `scripts/ci_probe.py`, the CI probes and the `merge_group` triggers in
  CI and CodeQL are gone (main has no merge queue).
- The Python-version handshake between CI's jobs, constant since the project became 3.13-only.
- Branch hygiene's `pre-pr/` rules: no `pre-pr/` branches are left, so a closed pull request now only tags a merged
  head (closes #135).
- `tests/test_ci_concurrency.py`, which asserted workflow text, and the allowlist entries nothing matches any more.
