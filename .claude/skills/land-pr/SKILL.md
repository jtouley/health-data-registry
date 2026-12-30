---
name: land-pr
description: How a change to health-data-registry lands. Use before opening, reviewing, running the fix round on, approving or merging a pull request - the steps, the review round, the fix round and the boundaries.
---

# Land a pull request

## How changes land

The goal: nothing red merges, and every PR gets one independent review round and one fix round before it merges.
Every finding is either fixed in the PR or noted in the PR as a nit, and nothing else: no follow-up issues (the
maintainer's rule of 20 Dec 2026).

One PR per workstream, one commit per section, squash-merged (the maintainer's decision of 20 Dec 2026). Split a
workstream into more PRs only where a hard rule or the Trusted gate's gate-file rule requires it (a change to
`trusted-gate.yml` or `ratchet.py` comes only with tests, the allowlist and `docs/`).

A change goes straight to its PR branch, and the PR's own CI is the gate (the maintainer's decisions of
9 Dec 2026, which dropped the separate CI run before the PR and the push hook). In this order:

1. **Commit through the pre-commit hooks** (`make hooks`, once per checkout), on a branch from main.
2. **Merge `origin/main` in only when the branch conflicts with it.** A PR's CI tests the branch merged with main
   as main stood when that run started. A conflicting branch can't be merged that way, so it merges main in first.
   A branch without conflicts is not tested against later main commits; step 7's local check covers those.
3. **Push to the PR branch** and open the PR, as a draft while it is unfinished, if that helps.
4. **The PR's CI is the gate.** "CI result" is the one required CI check; a red run is fixed with a new commit on
   the same branch.
5. **One review round is posted** on the PR ([below](#review-round)).
6. **One fix round answers every posted finding** ([below](#fix-round)).
7. **Merge only on a green "CI result"** for the PR's head commit. The head may be behind main (the maintainer's
   decision of 11 Dec 2026) if the PR doesn't conflict with main and whoever merges it (never its builder or
   fix-round agent) first runs the local check of the merged tree in
   [the PR gate](../../../docs/dev/README.md#the-pr-gate), step 4, against the main it will merge into. If the check fails,
   merge main into the branch and wait for a new green "CI result" first. The check is narrower than CI, so main's
   own CI run after the merge is what catches the rest.

Then Claude may approve it (the maintainer's decision, 24 Nov 2026; GitHub doesn't let a PR's author approve their
own PR, and Scorecard counts only approvals from people with write access), and it is squash-merged into main. The
agent that built a PR or ran its fix round never approves or merges it: someone who didn't answer the findings
checks that they were answered.

The pre-commit hooks run the fast steps of CI's Checks job at commit (ruff, mypy, the lock file, contract versions
and generated files), refuse a commit on main, and run the tests the staged files affect
(`scripts/impacted_tests.py`; model completeness has its own hook). There is no push hook, and nobody needs to run the
full suite before a PR: the PR's CI is the one full run. The rest
of the tests, dbt (`make transform`) and the Projects kit (`make kit`) run only in CI, so a clean commit can still go
red there. A merge commit runs no commit hooks, so after merging main, `make docs`, `make contracts` and
`make contract-versions` save a red run. `make precheck`, the full CI run locally, is optional and slow on a 4-core
machine. [The PR gate](../../../docs/dev/README.md#the-pr-gate) covers the rest: CodeQL and the required check. Every CI run
runs everything, except that a docs-only pull request skips the dbt build and the tests; main has no merge queue.

### Review round

A review is worth most as an unanchored read: an agent that hasn't seen the builder's reasoning reads the diff as
it is, not as it was meant. So each review comes from a fresh agent whose entire prompt is the skill name and the
PR number (`/code-review 98`, `/sharp-edges 98`), and that agent posts its full review on the PR as a GitHub review
naming the skill. The builder first sees a review there, unedited. Builders never review their own PR, themselves
or through a fork, which carries their context.

A round is up to three reviews:

1. `/code-review <PR number>`, always.
2. One area review, the first that applies to the paths the PR touches:
   - Security (fetchers, the SQL sandbox, workflows, tokens, the hosted server): sharp-edges.
   - ODCS (any `*.odcs.yaml`, or the code that reads or generates them): odcs-data-contracts, whose reviewer also
     reads odcs-context when the PR touches a `context` block.
   - Data (`catalog/`, `contracts/`, `semantic/`, `transform/`, adapters, store, snapshot and export code,
     contract quality rules and dbt tests): using-dbt-for-analytics-engineering.
   - CI and merge gating (workflows, the ruleset): github-actions-templates.
   - Docs (the README, `docs/`, CONTRIBUTING, tool descriptions and helper text in `helpers.py`): better-writing.
3. A second area review only when the PR spans two or more of those areas: the next that applies, in the same
   order, so the ODCS review is never one of those left out. A workflow is in both Security and CI and merge gating,
   so a PR that changes one gets sharp-edges and github-actions-templates. A contract in `contracts/` is in both
   ODCS and Data.

A PR in none of the areas, such as a change to `analysis.py` alone, gets `/code-review` only. So does a mechanical
PR: a release PR, a Dependabot PR, an allowlist-only PR whose entries are not main-only, or a PR that changes one
control-plane config value (the gate audit's G10, the maintainer's decision of 20 Dec 2026). A mechanical PR that
touches `.github/workflows/`, the ruleset, a main-only allowlist entry (a loosened required check or a removed hook),
or the fetch, SQL-sandbox or hosted-server code still gets one area review, the first that applies (sharp-edges or
github-actions-templates), so nothing weakens the OpenSSF posture. For data PRs, the
evaluation's sealed question sets (`make eval`) are the functional review. An agent started as
`/<outside skill> <PR number>`, the two ODCS skills included, uses that skill as review criteria for the diff only
and runs none of its workflow (no scripts, installers, suites, builds or file edits).

### Fix round

Once the reviews are posted, the builder answers every finding once (the maintainer's decision, 9 Dec 2026, after
an audit against Anthropic's agent-harness guidance; reviews stay with fresh agents), with the criteria in
[the fix-round skill](../fix-round/SKILL.md): every finding is either fixed in the PR or noted in the PR
as a nit, and nothing else: no follow-up issues. A finding posted later is handled the same way, in the same PR; it
never starts a second review round. The round ends when the PR's head has a green "CI result".

### Boundaries

These hold for every change:

- **Every change lands through a PR,** the maintainer's included; nothing is pushed straight to main.
- **Commits go through the hooks; never `--no-verify`.** The hooks are CI's local twin, and skipping them moves a
  failure onto the PR or main. Unfinished work stays uncommitted or on a `wip/` branch until it passes them.
  Every commit carries the required trailers. One exception: the go-live eval's bot
  (`.github/workflows/golive-eval.yml`) commits the readiness export alone to a `bot/golive-runs-*` branch without
  trailers or hooks, and its PR's CI is its gate ([docs/dev/automation.md](../../../docs/dev/automation.md)).
- **Never rebase or force-push a PR branch.** Its reviews, replies and CI runs are tied to its commits;
  rewriting history cuts them loose. Merge main instead.
- **The Trusted gate** runs on every PR into main from main's copy, never the PR's, because a PR's own CI runs
  checks the PR can edit. It is advisory, never a required check
  ([#138](https://github.com/jtouley/health-data-registry/issues/138), closed as not planned). It fails a PR that lowers a coverage
  or mutation floor, adds a skip, pragma, type-ignore, noqa or lint relaxation not in
  `.github/ratchet-allowlist.txt`, loosens a required check, touches `eval/sealed/`, bypasses or removes a hook, or changes the gate's own files with anything but tests, the allowlist and docs
  ([docs/dev/README.md](../../../docs/dev/README.md#the-trusted-gate)). An allowlist entry lands in the same PR as the change
  that needs it, and the gate lists every entry a PR adds for the review round. Whoever merges compares that list at
  the head with the list at the commit the review round read: an entry first added after it (in the fix round) is
  unreviewed, so it goes back for review or out of the PR. The exception: an entry for a loosened required check or
  a removed hook counts only from main's copy, so it lands first, in a PR that changes nothing else.
- **Owner decisions are the maintainer's alone** (hard rule 3): agents never run `decide`, and a change to
  `control_plane/owner_decisions/` lands in a PR that changes nothing else.
- **Sealed sets stay sealed** (hard rule 14): no one reads `eval/sealed/` while developing or reviewing.
- **Branch cleanup.** `wip/*` and `claude/*` branches are deleted once their work is in main, or once an issue or
  PR comment records them as abandoned. The daily sweep in `branch-hygiene.yml` also archives (a tag, then a
  delete) CI probe branches, `wip/*` branches whose PRs are all closed, and a branch with no push for 7 days, but
  never an open PR's branch, `dependabot/*` or the keep list
  ([docs/dev/branch-hygiene.md](../../../docs/dev/branch-hygiene.md)).
