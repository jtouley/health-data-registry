### Changed

- CLAUDE.md and the developer docs match the gate audit (the maintainer's decision of 20 Dec 2026): an allowlist
  entry lands with the change that needs it, except one for a loosened required check or a removed hook; the
  Trusted gate's rule list drops the test-count, budget and mutation rules; release, Dependabot, allowlist-only and
  one-value control-plane config pull requests get `/code-review` only, plus one area review when they touch
  workflows, the ruleset, a main-only allowlist entry, or the fetch, SQL-sandbox or hosted-server code; CI runs everything on every run; branch hygiene has no
  `pre-pr/` rules.
- CLAUDE.md's "How changes land": one pull request per workstream, one commit per section, squash-merged; a
  workstream splits only where a hard rule or the Trusted gate's gate-file rule requires it.
- A review finding is fixed in the pull request it came from or answered as not a defect, never filed as a
  follow-up (CLAUDE.md and the fix-round skill); follow-up issues are only for out-of-scope work the maintainer
  asks for.
