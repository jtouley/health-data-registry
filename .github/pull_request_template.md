<!-- Title: `area: what changed`, under 72 characters. No patient data anywhere in this PR. -->

**What and why**


**Effect on users or on numbers**
<!-- Which answers can change, and how. "None" if no result can change. -->


**Tested**
<!-- Commands run and their results: make check, make check-contracts, make eval, and anything else the change needs. -->


**Checklist**
- [ ] New features and bug fixes add tests
- [ ] No data, secrets or patient information committed
- [ ] New dataset: catalog entry, ODCS contract with a `context` block, semantic model and dbt models, licence recorded
- [ ] A changelog fragment in `changelog.d/` (never CHANGELOG.md), if users would notice
- [ ] Review round posted to this PR by fresh agents, unedited (`/code-review <PR number>`)
- [ ] Area reviews posted for the paths touched (security, ODCS contracts, data, CI and merge gating, docs; see CLAUDE.md), one per skill (`/<skill> <PR number>`)
- [ ] One fix round by the builder (the fix-round skill), answering every posted finding
- [ ] Unfixed findings noted here as nits (no follow-up issues)
- [ ] "CI result" green on this PR's head commit before merge

**Owner steps**
<!-- Anything only the maintainer can do (settings, secrets, variables), or "none". -->


Closes #
