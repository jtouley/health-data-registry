### Changed

- CLAUDE.md and the developer docs match the gate audit (the maintainer's decision of 20 Dec 2026): an allowlist
  entry lands with the change that needs it, except one for a loosened required check or a removed hook; the
  Trusted gate's rule list drops the test-count, budget and mutation rules; release, Dependabot, allowlist-only and
  one-value control-plane config pull requests get `/code-review` only, plus one area review when they touch
  workflows, the ruleset, a main-only allowlist entry, or the fetch, SQL-sandbox or hosted-server code; CI runs everything on every run; branch hygiene has no
  `pre-pr/` rules.
- The go-live eval's readiness pull request no longer waits for the Trusted gate (the gate audit's G17, #1017). The
  bot merges it itself once GitHub Actions' "CI result" passed on the commit it pushed, naming that commit so a
  later push makes the merge fail, and only when main's ruleset requires "CI result" and GitHub lists only
  `control_plane/readiness_runs/` files. So a readiness pull request merges with no maintainer click (hard rule 17:
  the runs are the review). The Trusted gate is advisory and never a required check (#138, closed as not planned).
