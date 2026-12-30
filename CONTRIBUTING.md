# Contributing

Issues and pull requests are welcome. The project has one maintainer, so for anything larger than a small fix,
open an issue first to agree the change.

- **Bugs, wrong numbers and dataset requests:** use the forms in `.github/ISSUE_TEMPLATE/`. A
  Wrong number report starts with `type: bug` and `priority: p1`.
- **Issues carry a type, an area and a priority.** Every issue an agent files carries a `type: ...`, an
  `area: ...` and a `priority: ...` label (p0 only when a physician is misled or blocked today), and a phase label
  when it belongs to the current plan. Other follow-ups and findings use the **Task or finding** form, which asks
  for the type and area. An issue opened from the website or the API without all three gets `needs-triage`
  ([`issue-triage.yml`](.github/workflows/issue-triage.yml)) until the maintainer labels it. Issues that the
  repository's own workflows open (mutation survivors, drift and refresh reports) don't pass through it, because
  GitHub starts no workflow for them, so each workflow gives its issues a type, an area and a priority (or
  `needs-triage`) itself.
- **Vulnerabilities:** don't open an issue. Follow [SECURITY.md](SECURITY.md).
- **Conduct:** see [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md).

No Developer Certificate of Origin sign-off and no CLA are required. By opening a pull request you agree that your
contribution is licensed under the [Apache License 2.0](LICENSE).

## Setting up

```bash
make install   # uv sync
make hooks     # once per checkout: the commit hooks, which run the tests your change affects
# Optional: make check (lint, types, all tests), make precheck (the full CI run), make mutate (mutation tests)
make help      # every target
```

`make hooks` installs the commit hooks from `.pre-commit-config.yaml` (a bare `pre-commit install` would need
pre-commit on your PATH); every commit goes through them, and no commit skips them. There is no push hook any
more: a checkout that ran `make hooks` before 9 Dec 2026 removes its old one with
`uv run pre-commit uninstall -t pre-push`. Tests marked `network` hit live
publishers and are left out of `make test`; run them with `make test-network`.

The hooks block what CI's Checks job would fail on, each only when what it reads changes:

- **At commit:** whitespace, LF line endings, YAML, TOML and JSON checks, merge markers, large files, private keys,
  data files, file names that differ only in case, broken symlinks, and shebangs that match the executable bit; no
  commit on main; ruff and mypy; actionlint with shellcheck on workflows; `uv.lock` in step with `pyproject.toml`;
  every changed contract carries its version bump and owner decision
  (`make contract-versions`); the files `make contracts` and `make docs` generate are current (run the target and
  stage what it wrote, and leave no untracked file where they read); `health-data-registry validate`; and every
  catalogued source has its dbt models (`tests/test_model_completeness.py`); and the tests the staged files affect
  (`scripts/impacted_tests.py`).
- **In CI only:** the rest of the tests, the dbt build on the fixtures and the Projects kit. There is no push hook.
  Mutation tests block no commit or merge: they are an optional manual run.

[The PR gate](docs/dev/README.md#what-blocks-at-commit-and-what-in-ci) lists each hook, what triggers it and what
stays CI-only.

## Requirements for every pull request

- Commit through the hooks: they run ruff, mypy and the tests your change affects. The PR's CI is the one full run
  (every test, at least 85% coverage). `make check` and `make precheck` are optional.
- Mutation tests are an optional manual run that gates nothing (hard rule 13): `make mutate` locally, on the
  functions you changed (floor 70%), or [`mutation.yml`](.github/workflows/mutation.yml) by hand (Actions,
  Mutation, Run workflow), which has no schedule. A run's survivors open an issue named after the pull request
  that added them (label `mutation-survivors`); kill each with a test, or explain in the issue why it is
  equivalent, then close it. No pull request, merge or release waits for them.
- Nothing red merges: commit through the hooks (merging `origin/main` in only when the branch conflicts with it),
  push the branch and open the PR. The PR's CI is the one full run, and the PR merges only on a green "CI result"
  ([the PR gate](docs/dev/README.md#the-pr-gate); the maintainer's decisions of 9 and 11 Dec 2026). CI fails on
  generated files or contract versions out of date, so after merging main, running `make docs`, `make contracts`
  or `make contract-versions` saves a red run. `make precheck` is optional: the full CI run locally.
- **New features and bug fixes add tests.** A bug fix includes a test that fails without it.
- A change users would notice adds a changelog fragment, `changelog.d/<short-name>.md`
  ([format](changelog.d/README.md)), and leaves `CHANGELOG.md` alone: each pull request then writes its own file,
  so two pull requests never conflict over the changelog. `CHANGELOG.md` changes only when a version is cut
  (`make changelog VERSION=X.Y.Z`).
- No data is committed. Snapshots live in the Hugging Face dataset, and only for sources whose terms allow it
  (see [licenses/README.md](licenses/README.md)). Small hand-written fixtures in `tests/` are the exception.
- No patient data, anywhere: not in issues, tests, fixtures or examples.
- The pull request template is filled in.

## Review

Every change, including the maintainer's, lands through a pull request; nothing is pushed straight to main. Each pull
request gets one review round, then one round of fixes, and then it is merged. Each review comes from a fresh agent
that has seen only the pull request, so it reads the change without the author's reasoning, and that agent posts
it on the pull request in full, unedited. A round is up to three reviews: a code review always, one area review
chosen by the paths your change touches (security-sensitive code first, then ODCS contracts, then data, then CI and
merge gating, then docs), and a second area review only when the change spans two or more of those areas
([the land-pr skill](.claude/skills/land-pr/SKILL.md#review-round)). A change in none of those areas gets the code
review only. For data changes,
the evaluation's sealed question sets (`make eval` checks them) are the functional review. Then you, the builder,
run the one fix round ([the fix-round skill](.claude/skills/fix-round/SKILL.md)): every posted finding is either
fixed in the pull request or noted in it as a nit, and nothing else: no follow-up issues. A finding posted later is
handled the same way, in the same pull request. There is no second review round, so expect a short, predictable
path to merge rather than repeated back-and-forth. Every pull request is
squash-merged into `main`, and its branch is deleted afterwards.

## Adding a dataset

A dataset is added in one pull request. Agents follow the
[add-source skill](.claude/skills/add-source/SKILL.md), which gives the whole order of work. Its core is three files:

1. **Catalog entry** in `catalog/`: agency, years, geography, research area (infectious disease, population
   denominator, covariate, or a place-code list), licence and terms, citation, and the publisher hosts it is fetched
   from (HTTPS only).
2. **ODCS data contract** in `contracts/`: every column with its type, unit (UCUM), codes (ICD, GBD cause, FIPS),
   missing and suppression codes (what each flag code means goes in the column's `enum` when the publisher documents
   the whole list), quality rules that assert only what the publisher's codebook states, and how its
   place labels reach `dim_place` ([adding a dataset](docs/dev/README.md#adding-a-dataset)).
3. **Semantic model** in `semantic/`: the metrics a question can ask for, with how each aggregates (rates and
   totals are never summed).

No question sets come with the pull request, and none run by themselves. The maintainer may start the optional
question tests for a `hosting: public` dataset ([go-live eval](docs/dev/automation.md#go-live-eval-golive-evalyml)).

Each fact about a dataset is written in one of these three files, once. `make contracts` writes everything that
repeats it: the staging and intermediate models, the condition lists and the dataset's port in the hub's data product.
`make contracts` also writes a plain mart for the dataset. Write its model contract by hand only for a mart that
renames or derives columns ([docs/dev/README.md](docs/dev/README.md#adding-a-dataset)).

`make check-contracts` must pass against the live source. The contract stays `status: draft`. Going live needs neither
the question tests nor `decide review` (hard rules 3 and 17). A dataset that isn't `hosting: public` gets no question
tests, so the maintainer reviews its contract before it merges (hard rule 3). The maintainer may record a review with
`health-data-registry decide review` ([docs/dev/README.md](docs/dev/README.md#contract-versions-and-owner-decisions)),
never by editing `status:` in the catalog. Sources whose terms forbid redistribution are fetched at run time and never
snapshotted.

If you want a dataset but can't do the work, open a **Dataset request** issue instead.
