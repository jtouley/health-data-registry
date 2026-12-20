### Changed

- CLAUDE.md and the developer docs match the gate audit (the maintainer's decision of 20 Dec 2026): an allowlist
  entry lands with the change that needs it, except one for a loosened required check or a removed hook; the
  Trusted gate's rule list drops the test-count, budget and mutation rules; release, Dependabot, allowlist-only and
  one-value config pull requests get `/code-review` only; CI runs everything on every run; branch hygiene has no
  `pre-pr/` rules.
- The go-live eval's readiness pull request no longer waits for the Trusted gate (the gate audit's G17, #1017): it
  turns on auto-merge when main's ruleset requires "CI result" and GitHub lists only `control_plane/readiness_runs/`
  files, for the commit the bot pushed (`expectedHeadOid`, checked when auto-merge is turned on). So a readiness pull request merges on a green "CI result" with no
  maintainer click (hard rule 17: the runs are the review). The Trusted gate is advisory and never a required check
  (#138, closed as not planned).
