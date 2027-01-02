# Developer docs

For people working on the code, contracts or evaluation. Clinicians start at the [README](../../README.md), the
[setup guide](../setup.md), the [tools reference](../tools.md) and the [data conventions](../data-conventions.md). Contribution rules are in [CONTRIBUTING.md](../../CONTRIBUTING.md); design decisions
are in [docs/adr/](../adr/README.md).

## Setup

You need [uv](https://docs.astral.sh/uv/) (it installs Python 3.13 if needed) and Git. Run everything from the repo
root.

```bash
git clone https://github.com/jtouley/health-data-registry.git
cd health-data-registry
make install            # uv sync, dev tools included
make hooks              # once: uv run pre-commit install (the commit hooks)
```

Every commit, by people and agents, goes through these hooks, which run the tests your change affects;
the pull request's CI is the one full run, and `make check` and `make precheck` are optional. `--no-verify` is never used. Unfinished
work is not committed to the PR branch: it stays uncommitted or goes on a separate WIP branch until it passes the hooks.

The outside skills the review round and the builders use (CLAUDE.md's skills table) are installed per session,
outside the repo: [outside-skills.md](outside-skills.md) has the steps. The two ODCS skills are the exception:
they are [versioned in the repo](outside-skills.md#the-odcs-skills).

## Commands

`make help` lists every target.

The README's images (`assets/readme/*.svg`, light and dark) come from one token set: edit and run
`python3 -I tools/readme_svg/gen.py`, never the SVGs by hand.

The start page, user guide and "What's new" page (`site/*.html`) and the README's "What you can ask" and coverage blocks come from
[docs/site.yaml](../site.yaml): edit it and run `make docs`, never the pages. `site/style.css` and the pictures are
edited by hand. `pages.yml` checks and deploys them.

| Command | What it does |
|---|---|
| `make install` | `uv sync` |
| `make check` | `lint`, `typecheck` and `test`: the quick local loop, not all of CI |
| `make precheck` | Optional: the full CI run locally, plus a generated-files drift check, stopping at the first failure ([below](#the-pr-gate)) |
| `make source ID=<id>` | Check one new source before its PR, or several (`ID="a b c"`) ([The short path](#the-short-path)); gates nothing |
| `make ratchet` | The Trusted gate's ratchet on `HEAD` against `BASE` (default `origin/main`), as the PR check will run it, without the required-check rule ([below](#the-trusted-gate)) |
| `make lint` / `make fmt` | Ruff lint and format check / fix |
| `make typecheck` | mypy, strict |
| `make test` | Offline tests with coverage, one worker per core (pytest-xdist); fails under 85% (`COV_FLOOR`) |
| `make test-network` | Live publisher tests in `tests/integration` (marker `network`) |
| `make smoke` | The C. auris in Michigan reference journey on a synthetic lake (marker `smoke`; see [Smoke journey](#smoke-journey)) |
| `make mutate` | Optional: mutation tests on the functions changed since `BASE` (default `origin/main`); fails under 70% killed (`MUTATION_FLOOR`); gates nothing |
| `make docs` | Regenerate `docs/helpers.md` from `src/health_data_registry/helpers.py`, the tool lists from the server, and the one-click install steps in README.md and docs/setup.md from `HDR_PUBLIC_URL` in `pyproject.toml` |
| `make refresh` | `health-data-registry refresh --all` into the local lake |
| `make serve` | Run the MCP server on stdio |
| `make serve-http` | The hosted read-only server over Streamable HTTP on port 7860 ([hosting.md](hosting.md); submitting it to Claude's Connectors Directory: [directory-submission.md](directory-submission.md)) |
| `make check-contracts` | Check each publisher still serves the fields its contract reads |
| `make contract-versions` | Check that every contract changed since `BASE` carries the bump its change class needs, and that new owner decisions match git history ([below](#contract-versions-and-owner-decisions)) |
| `make eval` | Verify the sealed blind sets; with `--run`, score a client run against them |

The CLI behind them: `health-data-registry serve | refresh <dataset>|--all [--max-rows N] | fetch <source> |
export-public --to hf://datasets/<org>/<name>|DIR [--run-date YYYY-MM-DD] | check-contracts | validate |
eval [--sealed DIR] [--run FILE] | decide compatibility|review|export` (`decide` is the maintainer's only;
[below](#contract-versions-and-owner-decisions)). `fetch <source>` refreshes one source. `export-public` publishes the sources
whose licence allows redistribution to the open data hub (cards, licence text, Parquet, `manifest.json`, tag
`release-<run date>`), lists the rest with a card and no data, and stops if a pre-publish check fails; it needs
`HF_TOKEN` only for an `hf://` target. `validate` loads and cross-checks every catalog entry, contract and
semantic model.

`make refresh` leaves the conference abstracts out: they are kept only in private stores. For a local copy, run
`uv run health-data-registry harvest-doi <conference> [--year YYYY]` (`idweek`, `shea`, `apic` or `icid`; without
`--year`, the latest catalogued one) into the same lake the server reads. CROI is crawled instead, over days
([automation.md](automation.md#croi-crawl-crawl-croiyml)).

The lake lives at `$HDR_LAKE` when it is set to a full path, else in a per-user data folder (Linux
`$XDG_DATA_HOME` or `~/.local/share`, macOS `~/Library/Application Support`, Windows `%LOCALAPPDATA%`, then
`health-data-registry/lake`); never in the folder the tool is started from. Set `HDR_LAKE=$PWD/lake` to keep a
repo-local lake (`lake/` is ignored by git). It is partitioned by source and run date
(`datasets/<id>/run_date=<date>/<snapshot>/`), with raw bytes under `raw/<sha256>` and one fetch-log row per
attempt under `fetch_log/source=<id>/`. `refresh --max-rows N` takes a development sample and marks the snapshot
partial. The lake is for maintainers and CI: the server reads a hosted source from the hub release in `$HDR_HUB`
(checked against its sha256), cached under `$HDR_CACHE` (default `~/.cache/health-data-registry`, bounded by `$HDR_CACHE_MAX_GB`, default 5, least
recently used first out; publishers' raw bytes are never kept there); `hub.py` has the order. Reading the hub needs no sign-in or
token. A restricted source (WHO GHO, under WHO's Terms and Conditions for datasets) is never published, and its raw
responses are never stored; its intermediate and mart tables are saved privately (`kept_live.py`): `live.py` reads it from the publisher per question, keeps the parsed records in memory for at
most 10 minutes, and every answer carries the attribution, licence and terms URL. `refresh --all` skips it. The server reads
only an immutable release: `HDR_HUB=hf://datasets/<org>/<name>@release-<run date>` pins one, and an unpinned
hub resolves to its newest `release-*` tag (the hosted server: the newest it can read,
[hosting.md](hosting.md)), recorded in every result; a branch such as `main` is refused. A
release built with a different contract version than the installed one is refused unless a maintainer's
decision in force lets the installed contract read the exact contract text the release was built with
([Contract versions and owner decisions](#contract-versions-and-owner-decisions)). Published tags never move: a
correction for the same run date is `release-<run date>.2` and the hub's `CHANGELOG.md` names the release it
supersedes.

What the hashes prove: a file's sha256 matching `manifest.json` shows the download is the file the manifest
names. It does not show that the manifest, the Hugging Face account or the publisher is trustworthy. Release
integrity and publisher provenance are separate controls; signed manifests (for example Sigstore) and build
attestations (SLSA provenance) for each release would add them, and are not in place yet.

Each source's entry in a release's `manifest.json` has a `quality` section for the weekly build's data tests
(dbt: staging, then intermediate, then public), so the MCP can show them:
`{"tool": "dbt" | null, "results": [{"test", "checks" (what it checks, in plain words), "status" (pass, warn or
fail), "rows_affected" (or null)}]}`. It is `{"tool": null, "results": []}` until the dbt build lands.
`export_public(..., quality={source_id: [results]})` fills it. Every hosted card, `describe_dataset` and
`get_provenance` also say how to add the source to a Claude project: the plugin (coming), the MCP server
reading the pinned release, or attaching the downloaded file by hand.

The scheduled refresh, crawls, sitemap snapshots, publishing and Space deploy run on GitHub Actions;
[automation.md](automation.md) lists each workflow, its schedule and limits, and the secrets and variables it
needs. Finished and inactive branches are archived (tagged, then deleted) by `branch-hygiene.yml`;
[branch-hygiene.md](branch-hygiene.md) explains it and how to restore a branch. Every Hugging Face repository is named by one convention, built in `naming.py`: see [naming.md](naming.md).
[crawler-audit.md](crawler-audit.md) lists every ingestion path and what each hard-codes for one source;
[ADR 0016](../adr/0016-crawler-factory.md) proposes how to move that into config. [access-audit.md](access-audit.md) is the access
audit's data dictionary and reviewer worksheet: what a failed automated read tells us about whether a clinician can
find and reuse a table. [study-manifest.md](study-manifest.md) describes the study manifest's schema and canonical
form (#905). [publication-revisions.md](publication-revisions.md) is the QA for `compare_publications`: a network
check and a procedure that reconcile both weekly printings of a year with CDC's finalized annual table (#903).
[research-connectors-test.md](research-connectors-test.md) is the manual test of the research workflow with the
connectors a clinician has authorized (#907), and says what CI's synthetic checks don't cover.
[evidence-table.md](evidence-table.md) describes the evidence table that links each number in one structured
abstract to its result and checks it (#906).

**Checking the crawl keys.** The `crawl` environment holds `CENSUS_API_KEY`, `SOCRATA_APP_TOKEN` and
`OPENALEX_API_KEY`. Its deployment branches must be set to `main` (Settings → Environments → `crawl`): that rule
is what keeps the keys off other branches, because a run on another branch uses that branch's copy of the
workflow, which can drop the workflow's own main-only check. To check the keys, open the Actions tab, choose
"Check crawl API keys", then "Run workflow" with the branch set to `main`. A second job checks that the Hugging
Face token the crawl jobs get can reach their datasets ([automation.md](automation.md#secrets-and-variables)).
The first makes one request each to the
Census API, data.cdc.gov and OpenAlex, and reports each key as rejected (the publisher's bad-key answer) or
not checked (no answer, a rate limit or an outage: try again later, and don't replace the key). Otherwise the
Census key and the Socrata token are reported as not rejected: both APIs also answer without a key, so a 200
doesn't show the key was applied. OpenAlex is asked for its rate-limit status, which it gives only to a valid
key, so its key is reported as accepted, or as not confirmed when the answer doesn't prove it. The run fails
unless every key is present, Census and Socrata are not rejected and OpenAlex is accepted. It never prints a
key, a request URL, response headers or a body, and writes nothing.

To run the server in Claude Code from a checkout:

```bash
claude mcp add health-data-registry -- uv run --directory "$PWD" health-data-registry serve
```

## The PR gate

A change goes straight to its PR branch, and the PR's own CI is the gate. The maintainer's decisions of
9 Dec 2026 dropped the separate CI run before the PR and the push hook that enforced it: main has no merge queue,
so that run and the PR's both ran everything, and every change ran the full CI twice. The only local gate is the
ordinary pre-commit hooks. The goal is that nothing red merges.

0. **Merge `origin/main` into the branch only when it conflicts with main** (`git fetch origin main && git merge
   origin/main`; the maintainer's decision of 11 Dec 2026). A PR's CI tests the branch merged with main
   (`refs/pull/<n>/merge`) as main stood when that run started. A conflicting branch can't be merged that way, so
   it merges main in first. A branch without conflicts is not tested against later main commits; step 4's local
   check covers those.
1. **Commit through the pre-commit hooks** (`make hooks`, once per checkout). They run the fast steps of CI's
   Checks job at commit, generated files and contract versions included
   ([below](#what-blocks-at-commit-and-what-in-ci)). There is no push hook; a checkout that ran `make hooks`
   before 9 Dec 2026 still has the old one, so remove it with `uv run pre-commit uninstall -t pre-push`. The tests,
   dbt (`make transform`) and the Projects kit (`make kit`) run only in CI. A merge commit runs no pre-commit hooks, so after merging main,
   running `make docs`, `make contracts` and `make contract-versions` by hand saves a red run. Mutation tests are
   not in CI: they are an optional manual run ([Manual mutation tests](#manual-mutation-tests)).

   **`make precheck`** is optional: the full CI run locally, stopping at the first failure:
   the contract-version check, all pre-commit hooks (actionlint with shellcheck included), lint, typecheck, tests
   with the coverage floor, the smoke journey, `make transform` (dbt on the fixtures; see the note on dbt packages
   below), the Projects kit build, and the generated-files drift check (`make docs` and `make contracts`, then
   nothing may change). Each step prints a PASS or FAIL line, and a summary follows. It checks the working tree, so
   commit first: CI checks the commit you push. It runs on macOS's bash 3.2 as well.

   `make transform` installs the dbt packages (`dbt deps`) only when `transform/dbt_packages/` is not already the
   locked install, then checks every installed file against the reviewed sha256s in
   `transform/package-digests.yml` (`scripts/dbt_packages.py`). The first install needs `hub.getdbt.com` and
   `codeload.github.com`; where a session's network blocks either, the step stops there until the packages are
   installed.
2. **Push the branch and open the PR,** as a draft while it is unfinished, if that helps. CI and CodeQL run on the
   PR. The PR's run is everything, with every test on Python 3.13 and the coverage floor (see [CI](#ci) below).
3. **Red?** Fix it with a new commit on the same branch (the hooks run again) and push. Never rebase or force-push
   a PR branch. Fix-round commits and merges of main take the same path.
4. **Merge only on a green "CI result"** for the PR's head commit, after independent final review of that commit.
   The head may be behind main (the maintainer's decision of 11 Dec 2026), as long as the PR doesn't conflict with
   main and the orchestrator first checks the merged tree locally. In a
   scratch worktree of the PR's head, so that your own checkout is left alone, run:

   ```sh
   git fetch origin main pull/<n>/head:pr-<n>
   git worktree add ../pr-<n> pr-<n> && cd ../pr-<n>
   git merge --no-commit origin/main && git rev-parse origin/main   # note the main commit you checked
   make install
   make contracts && make docs && git add -N . && git diff --exit-code   # nothing may change, new files included
   make contract-versions
   uv run health-data-registry validate
   uv run pytest tests/test_mutate_changed.py tests/test_model_completeness.py tests/test_publish.py tests/test_core.py
   cd - && git worktree remove --force ../pr-<n> && git branch -D pr-<n>
   ```

   The four test files are the ones that read the whole tree (the mutation shards, every model's completeness,
   every publishable dataset, the full catalog), so they are the tests two PRs that each passed alone most often
   break together. If any step fails, merge main into the branch and wait for a new green "CI result". If main
   moves past the commit you checked before you merge, run the check again. The check is narrower than CI (no dbt,
   kit, smoke journey or full test suite), so main's own CI run after the merge catches the rest. Main's ruleset
   doesn't require a branch to be up to date; requiring that is the maintainer's setting.

**What keeps a red PR from merging.** "CI result" is the one required CI check on main's ruleset, so GitHub refuses
to merge a PR whose head has not passed it. Nothing refuses a push to a PR branch: a red commit there is fixed by
the next one.

### What blocks at commit and what in CI

The maintainer's decision of 2 Dec 2026: "Pre-commit should block the other failures." Every check in CI's Checks
job that takes seconds has a local twin at commit, and `tests/test_ci_hooks.py` fails when a Checks step has
neither a hook nor a stated reason it has none. Each commit hook runs at commit only. Three fix files in place
instead of only checking them: trailing whitespace, end of file and line endings (`--fix=lf`). When one of them
fails, it has already fixed the file: stage the change and commit again. Most hooks run only when the files they
read are staged; `contract-versions` runs on every commit, because CI judges the whole branch, and returns at once
when the branch changes nothing it reads. `not-on-main` also runs on every commit and reads git
itself.

At commit (`.pre-commit-config.yaml`):

| Hook | Runs when these change | CI step it mirrors |
|---|---|---|
| whitespace, end of file, LF line endings (`mixed-line-ending --fix=lf`), YAML, TOML, JSON, merge markers, large files, private keys, data files, case conflicts, broken symlinks, shebangs and the executable bit | any file | Hooks |
| `not-on-main` (`commit_checks.py not-on-main`) | every commit; refuses one on `main`, stands aside in GitHub Actions (CI runs every hook on a checkout of main and commits nothing, so pre-commit-hooks' `no-commit-to-branch` would fail there) | none: every change lands through a pull request |
| `ruff-check`, `ruff-format`, `mypy` | Python | Hooks |
| `actionlint`, `shellcheck-present` | `.github/workflows/` | Hooks |
| `uv-lock` (`uv lock --check`) | `pyproject.toml`, `uv.lock` | Install dependencies (locked) |
| `contract-versions` (`contract_check`) | every commit; checks only when the branch changes `contracts/` (with `_change_classes.yaml`), `catalog/` or `control_plane/` | Contract versions bumped |
| `model-completeness` (`commit_checks.py model-completeness`: `pytest tests/test_model_completeness.py`, about 4 seconds) | `catalog/`, `contracts/`, `semantic/`, `control_plane/`, `transform/models/`, the package | Tests: every catalogued source has staging, intermediate and a keyed mart |
| `impacted-tests` (`commit_checks.py impacted-tests`; [below](#what-blocks-at-commit-and-what-in-ci)) | every commit; stands aside in GitHub Actions | none: the Tests jobs run every test |
| `generated-current` (`commit_checks.py generated`: `transform_gen --check`, `write_template.py --check` and `health-data-registry validate` on an empty lake, side by side) | each check when the files it reads change: `contracts/`, `catalog/`, `semantic/`, `control_plane/`, `transform/models/`, the package, README, CLAUDE.md, the generated docs, `template/`, `plugin/`, the marketplace, `pyproject.toml` | Hooks and kit, where CI runs this same hook (the separate "Generated files are current" step was a duplicate and is gone); validate has no CI step of its own (the tests reach it) |
| `complexipy` (`complexipy --diff` against the merge base of `origin/main`, or of the pull request's base in CI; limit 15 in `[tool.complexipy]`; under a second on the whole repo) | Python | Hooks |

`complexipy` fails a function the change adds that scores over 15, and an edited one over 15 that scores higher
than at the merge base; functions the change leaves alone pass, however high they score. It matches functions by
path and name, so a moved file or a renamed function counts as new: bring a function over 15 down to 15 before
moving or renaming it, or in the same pull request. `COMPLEXITY_BASE` names another base (a branch or a
commit); the hook still takes the merge base with it, and fails when there is none. A pull request's
run with no base fails; any other run with none (a push to main, the nightly run) compares with `HEAD`.

`contract-versions` compares with the merge base of `origin/main` as last fetched; it never fetches,
so `git fetch origin main` when main has moved. When `generated-current` fails, run `make contracts` or
`make docs` and stage what it wrote. It reads the working tree, so it refuses while an untracked file sits where one
of its checks reads: stage it if the commit needs it, or move it aside; `model-completeness` refuses the same way. Its three checks each load the whole registry, so they run at once: a commit that touches
Python source waits for the slowest (about 3 seconds), not the sum.

`impacted-tests` works out which test files the staged files affect, from their imports and names
(`scripts/impacted_tests.py`), and runs them in parallel:

- a changed test file;
- for a changed Python module, the tests that import it directly and the tests named for it;
- for a source's catalog, contract, semantic model or fixture, the tests named for the source, or else the tests
  that quote its id; for another fixture, the tests that quote its name;
- for a dbt file under `transform/models/`, the tests named for the model or quoting its name;
- for any other file, such as a workflow or the ratchet allowlist, the tests that quote its name.

A change that reaches more than a twentieth of the test files (`broad-share` in `[tool.impacted-tests]`), such as
`registry.py`, runs only the tests named for it, and a `conftest.py` runs none; the hook says so. Tests that run dbt
and the live checks are left to CI. It has no time limit. A merge commit runs no hooks; a conflicted merge
committed by hand runs the tests of the files that differ from both sides.

In CI only (too slow for a commit): the rest of the tests, the dbt build on the fixtures (`make transform`) and the
Projects kit (`make kit`). Mutation tests block no commit or merge: they are an optional manual run
([Manual mutation tests](#manual-mutation-tests)).

Not checked by the hooks: CodeQL (CI only), the tests a commit doesn't affect and the coverage floor.

The actionlint and shellcheck hooks need `uv sync` first: both tools come from the locked dev environment
(`actionlint-py` and `shellcheck-py`, pinned in `uv.lock`), and the `shellcheck-present` hook fails if shellcheck
is missing, because actionlint would otherwise skip its shell checks silently.

## The Trusted gate

A pull request's own CI runs the pull request's copy of `ci.yml`, the Makefile, `scripts/` and `pyproject.toml`,
so a pull request can edit the checks it is judged by. No person reviews pull requests here, so one check runs
code the pull request cannot change: **Trusted gate**
([`.github/workflows/trusted-gate.yml`](../../.github/workflows/trusted-gate.yml)). It runs on every pull request
into `main`. It is advisory, not a required check, and won't become one
([#138](https://github.com/jtouley/health-data-registry/issues/138), closed as not planned): a red gate is a finding
for the review round and the person who merges.

**How it stays trusted.** It runs on `pull_request_target`, so GitHub takes the workflow file from `main`, and it
checks out `main`'s commit (main's tip when the run starts), never the pull request's. It fetches the pull
request's commit as git objects and reads it as text (`git cat-file`, `git diff`), parsing Python with `ast`,
workflows with `yaml.safe_load` and TOML with `tomllib`: nothing from the pull request is imported, installed or
run. The token is `contents: read`, no secret is used, the uv cache is off, and only SHAs from the event payload
reach a shell. It has no `merge_group` trigger: main has no merge queue, and in one GitHub would run the queued
commit's copy of the workflow, so a pull request that changed `trusted-gate.yml` would report its own result. The
gate is not a required check (#138, closed as not planned), so a merge queue turned on later would not wait for it;
it would wait for "CI result", which needs `merge_group` back in `ci.yml` and `codeql.yml` first
([CI](#ci)). Adding `merge_group` back here as well would bring the self-reported run back.

**The event policy it needs.** Since 2 Dec 2026, GitHub blocks `pull_request_target` by default in public
repositories, unless an Actions event policy allows it
([changelog](https://github.blog/changelog/2026-11-02-pull_request_target-blocked-by-default-december-2)). A
blocked run ends in `startup_failure`. In this repository's runs it had no job, and the run view showed no
annotation. Every gate run from 4 Dec 2026 ended that way, and the workflow was turned off on 9 Dec
([#421](https://github.com/jtouley/health-data-registry/issues/421)). Only the maintainer can allow the event:

1. Settings → Actions → Policies: add an event policy targeted at the workflow file
   `.github/workflows/trusted-gate.yml` only, so that no other workflow gets the event. Allow only the event in the
   file's `on:` block, `pull_request_target` (event rules are an allowlist for the workflows they target). A policy
   set up before 20 Dec 2026 also allows `merge_group`: narrow it to `pull_request_target` alone, so that a
   `merge_group` trigger added back to the file later ends in `startup_failure` instead of running the queued
   commit's own copy of the gate. Leave "Restrict actors" and "Require lockfile" unset, so that pull requests from Dependabot and outside
   contributors still get the gate. Set its enforcement to active: in Evaluate mode the policy only reports, and the
   run is still blocked.
2. Turn the workflow back on (Actions → Trusted gate → Enable workflow).
3. Check that it works: edit the title of an open pull request into `main`. A `Trusted gate` run then starts, its
   job runs, and the run ends in success or failure, not `startup_failure`.
4. Check its scope, which step 3 can't show: open the policy and confirm its workflow target lists exactly
   `.github/workflows/trusted-gate.yml`. Policy insights (Settings → Actions → Policies) should show the new run
   as allowed by the policy, and the December `startup_failure` runs as blocked by the default rule.

That scope rests on the setting alone. A later change to `trusted-gate.yml` keeps the event without the policy
being looked at again, so review such a change with that in mind. No check yet fails a second workflow that
declares `pull_request_target` ([#993](https://github.com/jtouley/health-data-registry/issues/993)).

The preferred enforcement is a ruleset "required workflows" rule that pins `trusted-gate.yml` to
`refs/heads/main`: GitHub then runs main's copy on every pull request, whatever the pull request changes, and no
other job can stand in for it. `ci.yml` is not pinned, so a pull request that changes CI is tested with its own
CI; the ratchet is what stops that change from weakening the checks. GitHub offers that rule only in organisation
rulesets, and this repository belongs to a user account, so the gate runs on `pull_request_target` instead. A
status check is matched by name only, so the gate also fails a pull request that adds a second job reporting a
required check's name, or a job whose name is an expression it can't resolve.

**What it fails.** `python -m health_data_registry.ratchet` compares the pull request with its merge base and fails
when the change:

| Rule | Fails when the change | Allowlist? |
|---|---|---|
| threshold | lowers or removes a floor, fail-under or threshold in `pyproject.toml`, the Makefile, `scripts/`, the workflows or another tool config, or sets the coverage floor under 85 or the mutation floor under 70 anywhere there | no |
| escape hatch | adds a skip, skipif or xfail mark (found in the syntax tree, aliases included, so a string that names one is not one), a test deselection or a pytest `-m`/`-k` filter, a no-cover or no-mutate pragma, a type-ignore or noqa comment (in `tests/`, one that names the code it silences passes without an entry), an inline mypy setting, a ruff, mypy, coverage, pytest or mutmut relaxation in `pyproject.toml`, a relaxing ruff or mypy flag, or a command whose failure is ignored | yes |
| escape hatch (collection hooks) | adds or changes a collection hook or `pytest_plugins` binding (function, assignment, `+=`, import, or star import) in a `conftest.py` (`pytest_ignore_collect`, `pytest_collection_modifyitems`, `pytest_collect_file`, `pytest_pycollect_makeitem`, `pytest_collection`, `pytest_generate_tests`, `pytest_plugins`), judged by its syntax tree, so a comment or a blank line is no change; an unparsable conftest fails | yes, per version: the entry names the hook and a digest, so the next change needs a new entry |
| escape hatch (unreadable) | adds or changes a settings file beside `pyproject.toml` (`mypy.ini`, `setup.cfg`, `pytest.ini`, `tox.ini`, `.coveragerc`, a nested `ruff.toml` or `pyproject.toml`), puts a NUL byte in a script or config, or removes a TOML setting outright | no |
| links | adds a symbolic link or a submodule, which the gate can't read through | no |
| required check | removes or renames a check the ruleset requires, or adds another job reporting its name or a job with an unresolvable name; removes or narrows a `pull_request` trigger (`paths`, `paths-ignore`, `branches`, `branches-ignore`, `types`) on a workflow reporting a required check; changes the `if:` of a required job or a job it needs, old or newly needed; drops a job from what a required job waits for; adds continue-on-error to one of them or their steps; adds an `if:` to one of their steps | `if:` and `pull_request` triggers only, from `main`'s copy |
| sealed sets | touches `eval/sealed/` | no |
| hooks | adds the no-verify flag, the n flag of `git commit`, a hooks-path override or pre-commit's skip or allow-no-config variables in code, a workflow, the Makefile or `scripts/` (Markdown, reStructuredText and text files are prose, not read); removes a hook, changes a hook's execution/scope config (`entry`, `args`, `files`, `exclude`, `stages`, `types`, `types_or`, `exclude_types`, `language`, `always_run`, `pass_filenames`, `repo`, `rev`), or changes top-level `exclude`, `files`, or `default_stages` in `.pre-commit-config.yaml` | removed or changed hooks and top-level keys only, from `main`'s copy |
| gate files | changes the gate's own files with anything but tests, the allowlist, files under `docs/`, `CHANGELOG.md` and changelog fragments (`changelog.d/<short-name>.md`) | no |

The gate's own files are `trusted-gate.yml` and `src/health_data_registry/ratchet.py`. Note that `SECURITY.md`,
`CLAUDE.md` and this repository's other root Markdown files are not under `docs/`, so they can't come with a gate
change. The gate audit (the maintainer's decision of 20 Dec 2026, #1050) dropped three rules: a test count that
could only fall, the CI time budgets and the mutation-job rule. Mutation tests gate nothing (hard rule 13), and the
budgets are gone (#1053).

**What it doesn't cover: the sprawl baselines.** `make sprawl` and its hooks (`sprawl`, `jscpd`,
`jscpd-baseline`) ratchet against `.sprawl-baseline.json` and `.jscpd-baseline.json`, which sit outside this gate.
The gate has no rule for either baseline or for the settings that decide what counts (`[tool.check_sprawl]` and
`[tool.vulture]` in `pyproject.toml`, `.jscpd.json`). Like every other check, those are read from the pull
request's own tree. The tripwires inside the tree are these:
- `.sprawl-baseline.json` records `_settings_sha256`, a digest of those three settings blocks. Any change to them
  fails `scripts/check_sprawl.py` until `make sprawl-accept-new` records the new digest, and so does a deleted
  digest: `make sprawl-update` never records one.
- `--update` (`make sprawl-update`) only ever drops entries. Adding one takes `--accept-new`, which prints
  `NEW DEBT ACCEPTED` for each.
- `scripts/check_jscpd_baseline.py` fails on a clone the jscpd baseline lists that the tree no longer has.

So a looser setting or a grown baseline always shows up as a diff to one of those files, and spotting it is up to
the review round. Making the gate enforce "baselines only shrink, settings only tighten" would be a change to
`ratchet.py`, a gate file, and would land on its own.

Each failure names the file and line and says what weakened. An allowlistable one prints the exact entry after
`Allowlist entry:`; any other one prints its `Next step:`. The required checks come from the ruleset itself
(`GET /repos/{owner}/{repo}/rules/branches/main`); if that call fails or names no check, the gate fails.
`make ratchet` runs every rule but that one locally.

**The allowlist** is [`.github/ratchet-allowlist.txt`](../../.github/ratchet-allowlist.txt): one
`path :: exact stripped line` per entry (the file's header lists every entry shape). The gate reads it from the
pull request, so an entry lands in the same pull request as the change that needs it, and the gate lists every
entry a pull request adds (in its log, as a warning annotation and in the job summary), so the review round sees
each line a change allows itself. The exception is an entry for a loosened required check or a removed hook: those
waive the gate's strongest guarantees, so they count only from `main`'s copy. Land such an entry first, in a pull
request that changes nothing else; once it is on `main`, push or edit the pull request's title to run the gate
again (re-running the old run reuses the `main` it started with). The allowlist may hold any number of entries, but each must be well-formed,
which `tests/test_ratchet.py` checks on every run: it parses as `path :: line`; its path is a plain repo-relative
path to a file under an existing top-level directory (a file that a later pull request adds counts, so a typo below
the top level is not caught); and a comment with text stands above it in its own block, saying why. The comments
that open the file are its header and never count as an entry's reason, so leave a blank line after the header.
An entry that breaks one of these fails the tests of the allowlist's own pull request, with the line number and
the reason. The check also runs on `main` and on every later pull request, so one that removes or renames a
top-level directory an entry names fails it too, and can't fix the entry itself: first remove or update the entry
in a pull request that changes only the allowlist, merge it, then run the checks again.

**What it cannot stop.** A pull request that changes the gate's own files is judged by `main`'s gate, but once it
merges, the next pull request is judged by the changed gate; the gate only makes such a change stand alone
([#141](https://github.com/jtouley/health-data-registry/issues/141)). It reads text, so it doesn't see a check
weakened by logic (a test that asserts nothing, a step whose command is changed to `true`, a comparison flipped
inside a script), and an allowlist entry needs no person, only a review round that reads the gate's list of new
entries; one entry allows its line any number of times in that file
([#142](https://github.com/jtouley/health-data-registry/issues/142)). Its verdict on a pull request is from the
`main` it ran against: it doesn't run again when `main` moves.
It runs only after the pull request is open, not in `make precheck`
([#140](https://github.com/jtouley/health-data-registry/issues/140)).

### When the gate itself is wrong

The gate fails closed, and every pull request, a fix to the gate included, is judged by `main`'s copy. So a false
positive on most diffs, a change in the ruleset API's answer, a broken action pin or a `uv sync --locked` failure
on main's lock turns the gate red on every pull request. When every run ends in `startup_failure` with no job,
check the event policy first, in Policy insights ([above](#the-trusted-gate)). The gate is not a required check, so
a red one blocks no merge:

1. Open an issue recording what broke and the failing run.
2. Land the fix through the normal cycle (the hooks, the PR's CI, one review round, one fix round).
3. Confirm the next pull request gets a `Trusted gate` result, and close the issue.

The rulesets themselves are in [rulesets/](rulesets/README.md), with the maintainer's commands to compare, change
and roll them back.

## Architecture

[docs/architecture.md](../architecture.md) has the diagram, the module map and the data flow: adapter fetch → raw
bytes, hash-addressed → contract-driven normalise → snapshot + manifest → DuckDB read-only views → tools.

The MCP surface (`server.py`):

- **Tools** (all read-only): `list_sources`, `search_datasets`, `describe_dataset`, `suggest_datasets`,
  `get_series`, `get_aligned_with_gbd`, `get_rate`, `get_provenance`, `list_caveats`, `find_prior_work` (the
  conference abstract index) and `query_sql`, the guarded escape hatch. Results are CSV by default; `fmt="json"` gives
  structured output.
- **Helpers** (MCP prompts): `start_here`, `research_story`, `scope_an_area`, `find_opportunities`,
  `refine_hypothesis`, `build_story`, `help_me_fix_it`, `walk_me_through_install`, `set_up_my_project`; the same
  workflows ship as skills with hyphenated names (`/start-here`, ...). Their text lives in `helpers.py`;
  [docs/helpers.md](../helpers.md), `template/.claude/skills/` and `plugin/skills/` are generated from it by
  `make docs`, and a test fails if they differ. Never edit the generated files by hand.

When a tool's name, parameters, columns or refusals change in `server.py` or `tools.py`, update
[docs/tools.md](../tools.md) in the same PR; when a contract changes how a number is read (missing codes, total rows,
provisional status, uncertainty, places), update [docs/data-conventions.md](../data-conventions.md). The tool table in
README.md, docs/tools.md and CLAUDE.md is generated from the server's registry by `make docs`, and a test fails if it
drifts; the rest of docs/tools.md, and all of docs/data-conventions.md, is written by hand.

Everything a clinician reads (tool descriptions, helpers, refusals) follows the writing rules in
[ADR 0012](../adr/0012-built-for-clinicians.md): plain words, a next step, never a stack trace or an HTTP code.

## Tests

- **Synthetic data only.** Unit, property (Hypothesis) and metamorphic tests run on small hand-written fixtures and
  synthetic lakes. No public data is committed.
- **Network tests.** `tests/integration/test_live_<dataset>.py` fetch a small slice from the publisher at test time,
  write nothing to disk and are marked `network`. `make test` and CI's test job leave them out; run
  `make test-network` when you change an adapter, a contract or the fetcher. They also run nightly on main
  (`live-checks.yml`, [automation.md](automation.md#nightly-live-checks-live-checksyml)), which keeps one
  tracking issue open while any of them fails.
- **Mutation tests.** `scripts/mutate_changed.py` runs mutmut on the functions changed since the merge base and
  prints each mutant it did not kill. A function is changed when it holds an added, edited or deleted line, or
  reads a module-level name that a changed line defines (an allowlist entry, a limit, an import), directly or
  through names built from it; every method of a class whose attributes changed counts too, and so does every
  function of a new file. mutmut mutates function bodies only, so a change to a docstring or a comment makes no
  mutant, and the list names any changed module left with nothing to test. A survivor means the tests would not
  notice that change: add or sharpen a test, or explain why the mutant is equivalent. Every status but
  `killed` (and `caught by type check`) lowers the score, `no tests` and `skipped` included. `make mutate` is optional
  and not part of `make check`. The manual workflow runs the same check on main, never on pull requests ([Manual
  mutation tests](#manual-mutation-tests)), in shards: `--list` names the shards of the changed functions, one job per
  shard runs mutmut (at most 6 at once), and "Mutation result" applies the 70% floor to the summed counts and lists
  every mutant not killed. The plan job resolves the base once and hands it to every shard, so they scope to the
  same functions. Each shard generates mutants for its own module only. It starts from mutmut stats (which tests
  call which function) that the run's stats job collects once, over every test, on the commit it mutates, and
  mutmut collects stats again only for the tests the map links to a changed function and for every test in a
  changed test file. Without stats (`make mutate` locally), mutmut's stats run covers the test files that reach
  the module: by import, directly or through other modules, scripts/ and tools/ included, or by loading a file by
  path. Either way a test left out can only lower the score, never count a mutant as killed. Shards are named
  `<module>#<k>of<n>@<split>~<size>`: the changed functions, split by function, and a big function by the last digit of
  its mutant numbers. The planner works out the shard size from the work and `control_plane/mutation.toml` (hard rule
  16): the smallest size, at or above `min_shard_minutes`, whose shards fit `jobs_per_run`, and never so large that
  a shard could pass `shard_minutes`, the shard job's own time limit, at the measured `mutants_per_minute` (slower
  modules get smaller shards, `slow_modules`). Only when the work doesn't fit even at the largest size is the plan
  partial: whole modules while they fit. `--list` still succeeds and names every module it left out, the plan job
  warns, and "Mutation result" ends red, so the base does not move. The next run takes what was left out first, so
  successive runs rotate through the modules. A partial run covers only the modules it planned: no run covers the
  whole range, scores are never added up across runs, and a module too big to fit a run by itself is never mutated
  (the report names it). A local run has no job limit. The throughput figures are from 25 Nov 2026 and are refreshed
  by hand, when a shard job's duration disagrees with them, in a pull request that changes only that file. The split comes from the module's source and the changed functions alone, read with the
  same Python 3.13 in `--list` and in every shard; `<split>` is a hash of it, and a shard refuses an id whose
  hash differs from its own split, so an edit made after `--list` fails the shard instead of running the wrong
  mutants. Each shard also checks that every mutant of its module falls in exactly one shard. While a shard runs, `pyproject.toml`
  carries its `only_mutate` and test selection; a run stopped with Ctrl-C or SIGTERM restores it, and if a killed
  run leaves it edited, the next run refuses to start until you restore the file. Functions mutmut never mutates (under
  `# pragma: no mutate`, for instance) carry no weight, and `@overload` stubs count with their function. It
  fails if any shard failed its baseline, left mutants not checked, interrupted or crashed, found a mutant in no
  shard, or left no report, or if only some shards of a module were expected. A module with no mutable
  function, or a shard none of whose names matches a mutant, has nothing to mutate and passes, locally and in
  CI.
- **The real registry, its generated files and its model contracts are read once per worker.**
  `tests/registry_cache.py` caches the checkout's own registry, the transform files generated from it and its model
  contracts (`contracts/models`), and hands every caller its own copy (#1001). Before it, loading the registry alone
  took about two thirds of the suite's run time. A load is cached only for the checkout's root, read with the same
  `HDR_REGISTRY` and `HDR_CONTROL_PLANE` (the only environment variables a load reads), and only while nothing in
  the package has been replaced since the test started, beyond conftest's autouse patches. That holds however the
  test patches: pytest's `monkeypatch`, another `MonkeyPatch`, `unittest.mock` or a plain assignment. A test that
  patches the package, or loads a temporary registry, gets a real load, so a test that changes the catalog or a
  contract never needs to clear the cache. Tests that use `golive_enforced`, and loads made while test modules are
  collected, get their own entry, with the real go-live gate. Nothing is cached under mutmut (`MUTANT_UNDER_TEST`).
  The registry and the model contracts are kept as bytes pickled inside the worker and unpickled for each caller, so
  no test holds the kept copy.
- **New features and fixes add tests.** A bug fix includes a test that fails without it.

## CI

`.github/workflows/ci.yml` runs everything on every run: a pull request, a push to `main`, nightly and by hand. The one
exception is a pull request that changes only docs, which skips the dbt build and the tests.
Main has no merge queue, so a pull request's own run is the only one before the merge (the gate audit, the
maintainer's decision of 20 Dec 2026, which removed the narrowed pull-request runs that relied on a queue). Every
run has Checks with the kit, the dbt build, and every test on Python 3.13 with the coverage floor. Mutation tests
are not part of it: they are an optional manual run ([Manual mutation tests](#manual-mutation-tests)).

- **Docs only** (seconds): whether a pull request changes nothing but Markdown at the top of the repo or in `docs/`,
  `runbook/` or `.github/`. The rule is in [jtouley/shared-ci](https://github.com/jtouley/shared-ci), shared by several repos and
  followed live. If it gives no answer, everything runs.
- **Changes** (seconds): the merge base a pull request's checks compare with. A pull request whose merge base with
  its base branch can't be found fails here; any other event has none, on purpose.
- **Checks**: contract versions bumped (`make contract-versions`), then in parallel every pre-commit hook (ruff,
  mypy, actionlint, generated files current and the rest) and the Claude Projects kit.
- **dbt build**, on a runner of its own: `make transform` on the fixtures. Its two bad-fixture scenarios run side
  by side. Then `scripts/dbt_corrupt_raw.py` changes one source's pinned records file and checks that its staging
  model fails with the raw plugin's refusal, that everything built on it is skipped and that the gate names both,
  and `scripts/live_mart_parity.py` checks that every live mart check gives dbt's verdict, as built and once broken.
  Beside those checks, `scripts/dbt_repeat_build.py` runs `dbt run` again on a copy of the fixtures with every raw
  file's rows in reverse order, and fails naming each table whose rows or columns differ from the first build's.
  Beside all of that, `scripts/gate_normal_build.py` runs `dbt build` as the weekly refresh does, with the live-only
  and private-tier models off, and checks that the release gate passes it. The same build is the ingest smoke test
  (`tests/ingest_smoke_helpers.py`): a made-up partial for each adapter type is taken in by the real refresh or
  ingest from a fake publisher. The refreshed public samples are then checked in staging and in their marts, and
  read back through the MCP server from a local export. The private-tier samples stop at their private store and
  the live one is read live; neither is staged or exported. Every tool the server lists is then called once. A new
  adapter type, ingest kind or tool without a sample fails it.
- **Tests**: `pytest -n auto` (one worker per core), in 6 shards on Python 3.13, on runners of their own
  (`tests/sharding.py`: `--shard K/N` collects and runs only the test files of the Kth of N shares, so the shards
  run each test once and none spends time collecting the others' files). Shares are whole files:
  `tests/shard_weights.json` records each test file's seconds, each file goes to the shard with the least time so
  far, heaviest first, and a file not listed weighs its `default_s`. Each shard ends its log with its 25 slowest
  tests and each file's seconds. When the shards' times drift apart, or after a change that moves many files' times,
  refresh the weights from a CI run's logs with the command at the top of `tests/sharding.py`, so no weight is
  measured on anyone's own machine. Each shard collects coverage. The shard count is `TEST_SHARDS` at the top of
  `ci.yml`, and the matrix must list the same shards (the Tests job fails otherwise). A shard whose share is empty
  (fewer test files than shards) passes; one whose files hold no test the run selects fails, as does any run that
  selects nothing. Test files named on the command line are split the same way, after collection; a test file
  `tests/sharding.py` doesn't find is run by every shard rather than by none. To run one shard locally:
  `uv run pytest -m "not network" -n auto --shard 1/6`.
- **CI result**, the one required CI check: it passes only when every job passed, and a cancelled run fails it. It
  then combines the test shards' coverage and checks the floor (`COV_FLOOR` in the Makefile, `make -s cov-floor`)
  on the whole suite, with `coverage` at `uv.lock`'s version and no project install. Time never decides it: no job
  or step of a CI run measures time.
- **Report a red main** (main only): when a push to main or the nightly run fails, it opens the one open issue
  "main is red", or comments on it, with the run and its failed jobs
  ([#998](https://github.com/jtouley/health-data-registry/issues/998)). It holds `issues: write`, the only write in CI, on that job alone. It never runs on a pull request, and CI result
  doesn't wait for it, so it can't hold up a merge. Fix main in a pull request, then close the issue.

**Every commit on main gets its own CI run.** Each push to main has a concurrency group of its own (keyed by
commit), so no push cancels or replaces another's run, and two merges that break only together show red on the
later commit (the maintainer's decision of 13 Dec 2026, after a shared group dropped such a run). Quick merges
queue one full run each. CodeQL's pushes to main still share one group: a newer push replaces a CodeQL run still
waiting to start, never a running one. The release, the Space deploy and the hub refresh go ahead only when a push
run of CI passed on their exact commit (`verify-main-ci.yml`), so tag only a commit whose push run on main passed. A
later push to main never replaces a nightly or manual run.
The routing check keeps one run per push to main, because it compares each push's tip with the tip before it.

**Job limits.** Checks, dbt build and Tests: 45 minutes. Changes: 5. CI result: 5. These catch a hung job; they are
not time targets, and time never decides a CI run (#345). The 45 minutes are three times the slowest full Tests run
seen when Tests were still cancelled at 15 minutes (#489).

**CI time: a nightly regression run, never a limit that fails a CI run.** The maintainer's decision (2 Dec 2026):
"Why run this in CI at all then? Make it a nightly regression run only." `.github/workflows/ci-time.yml` runs
`scripts/ci_time.py` nightly (05:13 UTC, after CI's own nightly full run) and by hand, on main only, with
`contents: read` and `issues: write` and nothing more:

- It judges main's newest green CI run (push, nightly or by hand) against the 20 green runs before it, read from
  the Actions API. That history is the only yardstick: there are no fixed time budgets (the gate audit's G6,
  20 Dec 2026).
- A job is flagged as a regression when its work time (its steps without the runner's own steps, the checkout,
  the setup and the locked install, so queue time and a slow download don't count) is over both 1.25 times the
  history's p90 and the history's median plus 60 seconds, with at least 5 runs of history. The history moves with
  main, so it catches a step change, not a slow drift, and a regression left alone becomes the baseline after 20
  runs. The run's critical path is not judged yet
  ([#1054](https://github.com/jtouley/health-data-registry/issues/1054)).
- The step summary always has the whole table. A flag opens the one open issue titled "CI time regression" with
  the label `type: ci`, or comments on it, once per judged run. Fix the slowdown and close the issue.
- A flag never fails the nightly run; a real error does (the API unreadable, no green run on main), so a broken
  check is red rather than silent. `tests/test_ci_time.py` checks the flagging on synthetic timings, and that no CI
  job measures time.

**Routing check.** `.github/workflows/routing.yml` is a separate workflow, not part of "CI result" and not
required. It runs on a pull request into main and on the push to main when it merges, when `scripts/ci_impact.py`
says the change can affect routing (its `routing` output: a module the two tools run, the check itself, or catalog/,
semantic/, contracts/, control_plane/), and every night; never by hand. It ranks each question's expected datasets
with `search_datasets` and `suggest_datasets` on two commits (a pull request's merge commit and main; a push's new
and earlier tips of main) and fails if any question ranks lower. It needs no Claude API key and no lake. A pull
request runs the public DEV set only, on the plain `pull_request` trigger; its per-question rows go to the job
summary. The sealed set runs only on main after merge and at night, in the `eval` environment, and reports totals
only; a failed run on main comments on the issue "Routing check failures on main". The workflow's header and
[eval/README.md](../../eval/README.md#the-routing-check) explain why.

**A merge queue, if one is ever wanted.** `ci.yml` and `codeql.yml` have no `merge_group` trigger, so a queue
turned on as things stand would get no "CI result" for a queued entry, so each entry would time out and be dropped
(GitHub's queue status-check timeout, 60 minutes by default), merging nothing: it fails closed. Turning one on
means adding the trigger back to both, in the same pull request as the ruleset change, and deciding then whether a
pull request's own run may do less.

## Manual mutation tests

`.github/workflows/mutation.yml` runs only by hand, on main (Actions, Mutation, Run workflow); it has no schedule. It
mutates every function changed on main since the last green run (`scripts/mutation_nightly.py base`; before the
first, since the commit that added the workflow). A dispatch may give an earlier base, never a later one, so no
change is skipped. A red run never moves the base: the next run covers its range again.

- **Plan** lists the shards (`scripts/mutate_changed.py --list`). **Mutation stats** collects mutmut's stats over
  every test once, on this commit, and every shard starts from them. **Mutation tests (shard)** runs one shard,
  at most 6 at once, each with the `shard_minutes` limit. **Mutation result** applies the 70% floor to the total and fails
  closed, as above.
- **Survivors** open or update one issue per originating pull request or commit (label `mutation-survivors`,
  title "Mutation survivors from #N"): the newest commit since the base that changed a line of the survivor's
  function, or else its file. Kill each survivor with a test, or explain in the issue why it is equivalent, then
  close the issue. A closed issue that already lists the same survivors is not reopened.
- **The run's own failure** (a red run) shows on the run, and the next run covers the same range.
- **Know what a run covers before starting it.** With no schedule, the range since the last green run keeps
  growing between runs, and a red run never moves the base, so a run after a long gap or a red run can mean
  hundreds of shards (at most 6 at once, up to `shard_minutes` each). The base can't move forward: that would skip
  changes. To get back to a small range, kill or explain the open survivors and start a run that ends green. That
  isn't possible while the plan is partial, which ends red whatever the survivors: it takes more capacity (a second
  matrix, or a longer `shard_minutes`).
  Follow-up #856 weighs a maintainer-chosen later base, marked partial.
- **Mutation gates nothing** (hard rule 13; the maintainer's decision of 12 Dec 2026: "Fix the mutation gate once and for all, just pull it as an optional run, no schedule."). No pull
  request, merge, data refresh, hub publish, v-tag release or Space deploy waits for a mutation run or a survivor
  issue, and `make check` does not run them; survivors are followed up in their issues.

## Smoke journey

`make smoke` runs the project spec's reference journey: a clinician asks about C. auris in Michigan in 2024.
The spec itself is not in this repo; [docs/architecture.md](../architecture.md) describes the design it set
out, and the journey is defined by `tests/smoke/test_c_auris_journey.py`. It is part of `make test`, so CI runs it
in the test job whenever a change can reach it, and on every full run.

- **Offline, enforced.** `tests/smoke/conftest.py` makes any connection or DNS lookup off this machine fail the
  test, so a stray fetch can't quietly read live data.
- **What it drives.** The real MCP server (`server.build_server`) over the real `catalog/`, `contracts/` and
  `semantic/`, reading a lake built at test time from hand-written rows in `tests/smoke/fixtures.py`. The
  numbers are made up and unlike the published ones, and nothing is written to the repo.

The steps, one test each (`test_stepN_...` in `tests/smoke/test_c_auris_journey.py`):

1. `suggest_datasets` offers `cdc_nndss_weekly` and nothing else.
2. `describe_dataset` names both C. auris series and the flag codes.
3. `get_series` returns clinical and screening as separate series. Each has its year-end running total and
   next year's unverified restatement. They are never added, and total rows are left out.
4. A flagged place stays empty with its flag, never a zero.
5. `get_rate` divides by the Census population, returns the 95% interval with each rate, never adds the two
   rates, and labels the screening rate "screening detections, not incidence".
6. `list_caveats` keeps NNDSS, CDC's tracking page and the AR Lab Network apart.
7. An uncatalogued source shows no number, and only NNDSS is offered for it.
8. `get_provenance` names the exact fetch.

Every table's provenance line must be complete and carry the sha256 of the raw bytes.

- **The DEV trial questions.** The eval has two splits: DEV (`eval/dev/dev.jsonl`), which anyone may read and
  tune against, and TEST, which is held out and sealed ([eval/README.md](../../eval/README.md)). The smoke test
  scores the four DEV questions tagged `source: trial` with `eval/scorer.py`. A scripted client
  (`tests/smoke/client.py`) writes a reply from the tool responses only, and the reply must pass Class, Target,
  Provenance and the fabrication gate. Three pass today: C. auris, measles and vaccination. HIV care waits on
  #37 (see below). Replies that add clinical to screening, add two rates, or give a number no tool returned
  must fail. The smoke test never reads the TEST split or `eval/sealed/`.
- **Only NNDSS is catalogued for C. auris.** CDC's tracking page and the AR Lab Network have no catalog entry
  yet, so their steps check that the server shows no number for them. When one is catalogued, add its series
  to the journey.
- **Behaviour still to come** is `xfail(strict=True, raises=AssertionError)`, naming its issue: HIV care
  declined rather than offered RESP-NET (#37 item 9), the AR Lab Network question offered only NNDSS (#48), and
  decline fields that a machine can read in csv (#37 item 3). When the fix lands the test fails as XPASS;
  remove the mark in the same pull request.

## Adding a dataset

### The short path

The [add-source skill](../../.claude/skills/add-source/SKILL.md) gives the whole order of work; this is its core.

A source that only needs configuration takes three files, written by hand: `catalog/<id>.yaml`,
`contracts/<id>.odcs.yaml` and `semantic/<id>.yaml`. `make contracts` writes a plain mart for it (below).

1. Write the files. Start from a catalogued source of the same `source.type` and shape: for a weekly percentage
   from Socrata, `cdc_covid_adult_coverage`; for a table on a web page, `cdc_tb_age_group`. An `html_table`,
   `https_file` or `pdf_table` source also declares the columns the adapter adds (`document_url`, `document_sha256`,
   `document_retrieved_at`); `make source` names any that are missing.

   For report workbooks, `https_file` has two more settings. `linked` reads the files a page (`api_url`) links, by
   their link text, one per place; a file it can't read is listed with the load and the others load. `cells` reads an
   xlsx sheet that isn't one table as one record per filled cell (`every_sheet` reads each visible sheet), leaving the
   layout to staging: the `grid_labels` extension adds each figure's row and column labels, and `file_fields` adds to
   every cell a value the file prints once, such as its "as of" date. `skip_blank_rows` leaves out a table's rows with
   every cell empty. The person-level row check reads what a file holds before columns are dropped or cells reshaped;
   a linked file it flags is held back and listed, and the others load.
2. Run `make source ID=<id>`. It generates what follows from them and prints PASS or FAIL for each step: validate,
   contract versions, the fixture, the tests about this source, its dbt models and their tests on the fixtures, a
   live read into a scratch lake under `lake/source-check/` (where the contract's rules run on the real data), what
   the tools answer with and without the source, and the DEV routing questions. It takes the place of running those
   commands one by one.
3. Read the fixture rows it drafted, and correct them, with `row_count` in the fixture's `manifest.json`. It never
   overwrites a fixture. Read the answers too: a `CHANGED` line is a question that now reaches your source first.
   Where your source covers only part of what was asked (pregnant women, for a question about flu vaccination),
   give its condition a narrower name. A `CHECK` line is something to look at, and each `compare_rates` or
   `get_trend` refusal is either right for the source or a fault in its series.
4. Add a `changelog.d/` note, commit and open the PR.

For the answers, `make source` asks up to 200 of the source's place labels one by one and runs `compare_rates` and
`get_trend` on its series. It first reads into the scratch lake any redistributable source with the same conditions
that isn't there yet. `ASK="one question; another"` adds questions and shows which source each search tool names first,
without and with the new one. After an edit, `make source ID=<id> ONLY=answers` runs generate, validate and the
answers alone; it reads a source again only when its catalog entry or contract changed. The last run before the PR is
the full one.

The PR's CI is the one full run. `make source` gates nothing and CI doesn't run it. It doesn't list place labels on
the real data that reach no `dim_place` key; only the dbt build does. A source whose terms forbid keeping a copy is
read into memory only, and dbt is skipped for it.

For several sources in one PR, name them all (`make source ID="a b c"`), make one commit per source, and let the PR
have one CI run and one review round.

### The parts

One pull request; the [add-source skill](../../.claude/skills/add-source/SKILL.md) gives the order of work, and this
section the facts. Scope is infectious disease, the population denominators of its rates,
area-level covariates that explain its rates, such as social vulnerability
([ADR 0019](../adr/0019-covariates-for-infectious-disease-rates.md)), and place-code lists that match place names and
codes between sources ([ADR 0030](../adr/0030-place-code-reference-lists.md): `research_areas: [reference]`, no
conditions or series).

Every source contract says how its place labels reach `dim_place`, in its schema's `conformedDimensions.place`, and
`validate` fails without it. `match` is one of `state_name` (a name or postal abbreviation, in `column`), `label`
(only the labels its `places` map lists), `fips` (`stateColumn`, `countyColumn`), `iso3`, `fixed` (one place) or
`none` (with the reason in `unresolved`). `matchOnly: true` keeps the places for dbt matching only: they are then no
coverage claim and change no answer. A covariate's catalog entry sets
`research_areas: [covariate]` and declares no conditions, series, GBD cause or `id_areas` (it keeps the GBD
location crosswalk), so it never answers a question on its own.

1. `catalog/<id>.yaml`: agency, publisher, level, years, geography, shape, grain, refresh cadence, licence and
   terms, citation, source host and dataset, codebook URL, caveats, the GBD cause and location crosswalk, and a
   one-line `summary`, which the hub's data product shows (the title when unset).
2. `contracts/<id>.odcs.yaml` (ODCS v3.2.0): every column with its type and unit, codes, missing and suppression
   codes, total rows, and quality rules that assert only what the codebook states. A fact that changes a number
   comes only from the publisher's codebook, an exact structural fact, or a maintainer's reviewed declaration;
   anything else is an open question in the contract ([ADR 0007](../adr/0007-odcs-contracts-and-semantic-models.md)).
   Use the standard's own field for a fact where it has one
   ([which field holds which fact](../adr/0007-odcs-contracts-and-semantic-models.md#which-field-holds-which-fact-note-of-24-dec-2026-1152)):
   - **Flag codes** go in the flag column's `enum`, each with a `label`, when the publisher documents the whole list.
     Otherwise they go in `customProperties.flagCodes`, with a description that starts "Known codes, list may not be
     complete". Never both: the registry refuses it.
   - **What must not be done with the data** goes in `context.constraints`, each citing its source: on the contract
     for what holds everywhere, on the table for the rest. State only what the contract already declares.
   - **A server** that answers queries is `type: api`; a web page or a file download is `type: custom`. Both carry a
     `location`. ODCS has no `https` type.
   - **An exact row count** is `mustBe: n`. `mustBeBetween` leaves out both ends.

   `validate` checks the file against the official ODCS schema (`odcs_schema.py`) and names the place that doesn't fit.
3. `semantic/<id>.yaml`: dimensions, measures and metrics, each with its aggregation rule. Frequency counts are
   summed with total rows excluded; rates and estimates are never summed. Trends and signals
   never join figures that share a period: declare `separates: true` on a dimension whose values are never one series
   even when their periods differ (units, sampling sites, clinical items), `per_figure: true` on a fact of one figure
   (a sample's identifier), and `week_ends: sunday` on a weekly time dimension dated by the Sunday that ends it.
   A live-only Socrata table too large to read whole declares `socrata.ask_by`. Declare the other names physicians use
   for the publisher's condition labels. Each has one home. A source with one condition (no condition column, one
   label in the catalog) puts them on its contract's table, as ODCS `synonyms`: `synonym`, `source`, `status:
   active`, the note as `description`, and `kind` and `quote` under `customProperties`; `validate` refuses
   `condition_synonyms` and `conditions.aliases` there. A source with several conditions lists them under
   `condition_synonyms`, which names each name's labels. A name is an older or common name, an abbreviation, the
   organism, or a wider label that holds the condition asked for (`kind: part_of`, such as Legionnaires' disease
   within legionellosis). Each synonym needs the `source` page from the publisher's own codebook or case
   definition, the `quote` on that page, and a plain-words `note` that is shown with every answer read through
   the synonym. The names moved from the catalog keep its shorter form on the contract (`kind: catalog_alias` and
   `review`, no quote or note). A name the publisher doesn't tie to the label stays out. Where the publisher changed a label
   between years, declare `labelCrosswalk` on the contract's condition column, with the publisher's evidence.
   Use `same_series` only where the publisher's text says the later label continues the earlier one. Otherwise
   use `related_not_same`, and the tools show both labels apart and never join them. dbt turns all of these into
   the conformed `dim_condition` and `dim_condition_link` marts (generated by `make contracts`), and the tools look
   conditions up there. How words are matched (general words, misspelling tolerance) is control-plane config, in
   `config/condition_matching.yaml`; the registry validates it at load.

The pull request carries no question sets, and none run by themselves. The maintainer may start the optional
question tests for a `hosting: public` dataset ([go-live eval](automation.md#go-live-eval-golive-evalyml), hard rule
17).

For a covariate: step 1's crosswalk is the GBD location crosswalk only, with no GBD cause; the catalog entry and
semantic model declare no conditions or series; and questions asked of it are infectious-disease questions that set
the covariate beside a rate (county Lyme rates by SVI quartile), never questions about the covariate alone.

Then run the new source's own checks: the commands are in the skill's
[step 9](../../.claude/skills/add-source/SKILL.md#9-run-in-this-order). The PR's CI runs the full suite.

What repeats those files is generated or read from them, never written again: `make contracts` writes the dataset's
output port in `contracts/health-data-registry.odps.yaml`, and `refresh.yml` (`hosting: public`) and `fill-private.yml`
(`private_store: records`) list their sources from the catalog. A dataset read from a host the hub's file doesn't
describe yet needs an input port there, by hand. A topic product (`contracts/products/`) lists its output ports by
hand, each a view; its input ports and every version are generated. A new view's contract declares its `view`, its
own `source_id` column and, where it selects labels, its own words for that column: `make contracts` writes the
mart's other columns into it, and keeps them current. A change they bring still needs the view's version bump.

The same pull request ships the source's dbt models on every layer (the maintainer's decision of 2 Dec 2026),
live-only sources included, whose models run in memory on each live read:

- staging and intermediate: `stg_<id>` and `int_<id>`, generated by `make contracts`;
- a mart that reads `int_<id>`: a fact (`fct_<id>`), or a dimension (`dim_<id>`) for a denominator or covariate
  that other models join to, such as `dim_census_county_pop`. With nothing written by hand, `make contracts` writes
  a plain mart, contract and all (`fct_<id>`): every column with the source contract's type, key, unit, value list and
  description, a `<column>_status`
  beside each optional number, and the snapshot id and raw sha256. Don't edit that file: declare the fact in the
  source contract instead. The one exception is its `version`: it follows the source contract's, but a change that comes from
  the catalog, the semantic model or the generator has no bump there, so raise it by hand when `make contract-versions` asks
  (`make contracts` keeps the higher of the two). A denominator, covariate or place-code list gets no plain mart:
  `make contracts` stops and names the `dim_<id>` to write. To take it over, or for a mart that derives or renames columns, write the model contract
  in `contracts/models/` yourself (starting at 0.1.0, without the generated header) with `{property: source, value: <id>}`, and `make contracts` generates its SQL and tests:
  each column is the intermediate column its `sourceField` names, or is built from its `derivedBy` declaration
  (`concat`, or `cases` with `otherwise`, whose conditions test `filled`, `blank`, `equals`, `oneOf`, `below`,
  `atMost`, `matches` or `all`; `oneOf` takes a list of texts, or `{sourceContract: <property>}` for a list the
  source contract declares), and whose values can name a fact of the source contract as
  `{sourceContract: unreliableRule.threshold}`, or of its catalog
  entry as `{catalog: conditions.labels}`). A `cases` whose `otherwise` is a fallback the publisher's labels should
  never reach declares `otherwiseWarns: true`; every case and the `otherwise` must then be literal text, no case
  giving the `otherwise`'s text, and the mart gets a warning test, `<model>_<column>_never_otherwise`, that no row
  takes it (the row is kept). A `concat` reads only columns the source contract declares required,
  since one empty part would empty the whole value. `{visibleText: <column>}` is the column's text without characters
  nobody can see (zero-width spaces and joiners), otherwise unchanged, for a key beside the label as printed; the
  column is a text column the source contract declares required. `{newestOver: {column: release_date, within: [region, ...]}}`
  is true on a row whose `column` is the largest among the rows sharing its `within` columns, false on the others
  (for a table that republishes every period in each release, it says whether a row is from its period's newest
  release). It marks rows and removes none, and reads only columns the source contract declares required;
  `column` is a date, timestamp or number, and the `within` columns are compared as the source sent them, as the
  read layer's newest-release choice compares them. It is refused on a live-only source, whose live read fetches
  only some of its rows, and on a mart that reads a `sourceModel`. Nothing about a source is written in code. The
  mart carries each flag with its meaning, the published interval bounds, the coverage note and the period grain
  as columns, and declares `conformedDimensions`: for each of place, condition and time, the column that will key
  it to the conformed dimension (place and condition with `keyedBy`: `key`, `name` or `label`, place optionally
  with the `level` column; time with its `grain`; condition on the catalog's condition column, time on the
  semantic model's time dimension), or `{none: <reason>}`. Until the conformed dimensions exist this is a checked
  declaration, not a tested join. A grain the source contract doesn't declare as a key is a `candidateKey` (a
  warning-level test), never a `primaryKey`, until a maintainer confirms it. Add synthetic rows in
  `tests/fixtures/transform/`, and dbt unit tests for logic of the source's own (a derivation of a new kind, a
  hand-written model, a staging extension). It keeps every row with its flag and what it
  means, marks total rows and never sums them, and keeps published uncertainty ranges
  ([ADR 0018](../adr/0018-show-everything-qualify-dont-decide.md)).

`tests/test_model_completeness.py` fails when a catalogued dataset lacks any of the three, or its mart isn't keyed. The only exception is
declared in the source's own catalog entry, with its reason: `dbt_models: {status: pending, tracked_in: "#123",
reason: ...}` while the models are on their way (the test fails once they exist, so the entry is removed), or
`status: exempt` for a maintainer's decision that the source never gets them.

For a new source, `uv run python -m scripts.draft_fixture <id>` drafts those synthetic rows from the contract, only
where there are none, and names the rules they don't meet. It is a draft: read it, and add the rows the source's own
quirks need.

A plain source needs no dbt unit test: `tests/test_every_source_read.py` reads every stored source's fixture through
its staging, intermediate and mart SQL, and checks cell types, row counts, `published` statuses and total rows.

A plain source needs no live test either: `tests/integration/test_live_every_source.py` reads each source with none of
its own as a refresh does and runs its contract's quality rules and its key, so put a plausibility range in a contract
rule. It leaves out sources read with a browser. Add `tests/integration/test_live_<id>.py` where the source has
something more to check. Hand-written dbt unit tests, where a source needs them, go in their own files under
`transform/models/unit_tests/`, one per model they test (`staging_typing_<id>.yml`, `total_rows_<id>.yml`), so source
pull requests running side by side don't edit one shared file; `staging_typing.yml` keeps the tests written before
this layout. A new contract merges as `status: draft`. Going live needs neither the question tests nor `decide review`
(hard rules 3 and 17). A dataset that isn't `hosting: public` gets no question tests, so the maintainer reviews its
contract before it merges (hard rule 3). The maintainer may record a review with `health-data-registry decide review`
([Contract versions and owner decisions](#contract-versions-and-owner-decisions)); never by editing `status:` in the
catalog, which claims a review no decision records and fails `validate`. Sources whose terms forbid redistribution are
"listed, not hosted": they get a catalog entry and a contract, are fetched from the publisher at run time, and are
never published as snapshots ([ADR 0009](../adr/0009-licences-decide-mirroring.md)).

### A meeting that covers more than infectious disease

Some meetings publish every abstract, cardiology and critical care included, and the registry serves infectious
disease only (hard rule 11). Such a conference source (`portal: doi`, `private_store: rows`) declares which condition
tags of `control_plane/research_tags.yaml` count as an infection:

```yaml
infection_tags: [hiv, tuberculosis, sepsis]
```

- The harvest is unchanged: the private store keeps every abstract and every raw response.
- Each read (`private.served_rows`) keeps only the abstracts with one of those tags, for the tools, `query_sql` and
  the private-tier dbt models alike. It works the tags out again from the title and text by the current rules, so a
  rule change applies without a new harvest, and the served row carries those tags.
- The registry adds the caveat that the selection is by fixed words and can miss some, and refuses a tag the rules
  don't have. `entry.served_by_infection_tag` tells a surface that what it lists isn't the whole meeting.
- `find_prior_work` and `suggest_datasets` say the same, and a year read in full with no infection abstract counts
  as searched.
- The version an answer cites (`private-...`) covers the tags and the rules as well as the stored bytes, and a
  private-tier build pins them.
- If the rules can't be read, nothing of this source is served; the other sources load, and `validate` fails.

## Contract versions and owner decisions

An owner decision is a choice the maintainer records with `health-data-registry decide`: whether a newer contract
may read data built with an earlier one, and whether a contract version has been reviewed. Decisions live in the
control plane ([ADR 0017](../adr/0017-immutable-raw-reproducible-builds.md): state the maintainer decides, kept
outside the code, exported and checked by sha256), never in code or in a contract field. Agents never run
`decide`; it refuses to run in a Claude Code session.

Every change to a contract file (`contracts/**/*.odcs.yaml`) needs a version bump, and the bump's size follows the
change's class. The classes, and the ODCS paths in each, are config in
[`contracts/_change_classes.yaml`](../../contracts/_change_classes.yaml). This table shows the classes; the file
lists every path in each:

| Class | Bump | Compatible | What it covers |
|---|---|---|---|
| metadata | patch | yes | descriptions, caveats, open questions, citations, examples, a server's type, guidance for readers and AI tools (`context`), what a code means (an `enum` value's label and description), and the other names of a table or column (`synonyms`): words for people and AI tools |
| rules | minor or major | never | quality rules, total-row predicates, partial places, labels that are not incidence, units, freshness, and the other read-time rules listed in the file: the checks ran when the release was built |
| terms | minor or major | never | licence, redistribution, tier: what may be served or mirrored (hard rule 10) |
| schema (the default for any path no rule names) | minor or major | never | fields, types, required, keys, source fields, code lists: what the raw layer holds or staging reads (hard rule 15) |

A new contract (a new dataset's first contract) needs no bump and no decision.

`make contract-versions` (also the first step of `make precheck`, and CI's Checks job)
compares each changed contract with the merge base. It classifies with the stricter of main's
`_change_classes.yaml` and the pull request's, and counts a dataset as hub-served when either side's catalog says
`hosting: public`. It fails when:

- a contract changed without a bump, or with a bump of the wrong size (the message names the version to set);
- a contract was renamed with its content changed and no bump, or a hub-served contract was deleted;
- a decision claims compatibility across a change that isn't metadata;
- a decision new since the merge base names a contract text git history doesn't hold, or a class its texts don't
  have (CI reclassifies every new decision, so `decide` is never the only check);
- a catalog entry says `status: reviewed` with no review decision for its contract text;
- the owner-decision export lost or edited an event, or changed in a pull request that changes anything else;
- `contracts/_change_classes.yaml` changed in a pull request that changes anything else.

It also fails a metadata-only bump that doesn't keep the merge base's exact text in
`contracts/_history/<contract id>/<version>-<sha256>.yaml` (the message gives the `git show` that writes it), and
any edit or removal of a file there. It only notes, without failing, each kept text of a source's contract that
main's `_change_classes.yaml` reads and the pull request's doesn't (not of a model or control-plane contract): the
server will stop reading data built with that version until a release is rebuilt (or, for a private source, its
private copy is filled again), unless a decision covers it.

**Metadata-only changes need no decision** (the maintainer's decision of 20 Dec 2026,
[ADR 0026](../adr/0026-metadata-changes-need-no-decision.md)). When every path that differs between the text a hub
release or lake snapshot was built with and the installed text is metadata, the server reads it with no decision.
This is computed at load, never trusted from a label (`contract_history.py`): the kept text (or, on the hub, the
release's own `<source>/contract.odcs.yaml` where no text is kept) must match its sha256, id and version, and the diff is classified path by path with the same config as this check. Anything
else, including an unclassified path or a missing kept text, fails closed. The server logs each such read once,
with the dataset and both versions only.

It prints a note, without failing, when a hub-served contract changes in a class that isn't metadata: from the tag
that carries the change, hosted reads of that dataset stop until a rebuilt release passes the release gate. With no merge base it fails, rather than
pass a check that never ran; CI on main and nightly passes `--allow-no-base`.

A compatibility decision is no longer needed for a metadata-only change (above), but is still accepted. It lands
after the contract change it names is on main, in a pull request that changes
nothing but the export, and only the maintainer approves that pull request. On a full checkout of main, with the
contract committed, the maintainer runs (the versions are examples; use your own name and reason):

```bash
uv run health-data-registry decide compatibility cdc_nndss_weekly --from 0.1.0 --to 0.1.1 --class metadata \
  --by "YOUR NAME" --reason "Descriptions and open questions only; the stored rows are the same."
uv run health-data-registry decide review cdc_nndss_weekly --version 0.1.1 --state reviewed --by "YOUR NAME" \
  --reason "Read every column against the codebook."
```

`decide` classifies the change from the contract's git history and refuses anything but metadata. Each decision
names the exact contract texts by their sha256. When a version once named more than one text (it changed without
a bump), `decide` asks which one the release was built with: pass `--from-sha256` with the sha256 in the release
manifest's contract entry. It refuses a contract with uncommitted changes.

Each decision is one read-only file in the lake's `ops/decisions/` (or `--ops`; keep it in the private ops dataset
`<owner>/health-data-registry-ops-control`), and every attempt is logged in `ops/decisions_audit.jsonl`. The
command then rewrites the export in `control_plane/owner_decisions/`, but only from an ops log that already holds
every event the export has: on a machine whose log is empty or behind, it refuses and asks you to restore the log
from the ops dataset first. `decide export --check` confirms the export matches the log. The latest decision on a
subject is in force; an undo (`--withdraw`, or `--state draft`) is a new event. Readers follow a chain of
compatibility decisions (0.1.0 -> 0.1.1 -> 0.1.2).

Every reader (the server, the release gate, the CI check and dbt) runs the same checks on the export: its sha256,
its numbering, its count and every rule. If they fail, the server reads no decisions (every contract a draft,
nothing compatible) and says so in a caveat on every answer, while `validate`, the CI check and the dbt build fail.
A catalog entry that says reviewed with no decision behind it is shown as a draft with a caveat; the server still
starts. `$HDR_CONTROL_PLANE` (an absolute path) moves the export for every reader at once.

### covenant beside the contract-version check

[`covenant-versions.yml`](../../.github/workflows/covenant-versions.yml) runs `covenant versions`
([covenant](https://github.com/jtouley/covenant) v0.5.0) beside `contract_check` on a pull request into main that
touches `contracts/`, `covenant.yaml`, `tools/covenant/`, `control_plane/`, `contract_check`'s own code or the
workflow itself (#1319). It writes both verdicts and outputs to the job summary, and warns where the verdicts differ.
A verdict is for the whole run, so two refusals can be for different contracts or reasons: read both outputs before
counting them as agreement. It is advisory: the job passes or fails on covenant's verdict, "CI result" doesn't need
it, and `contract_check` stays the gate until the two are shown to agree.

`covenant.yaml` is there for reading and checking only. A new custom property in a contract goes on its
`custom_properties` list, in the same pull request. Until it does, this job is red on that pull request while "CI
result" is green. No test enforces the list: a test in the suite would make this advisory list a required check on
every new-source pull request.

covenant is locked on its own, at one full commit: a uv script and its lock in `tools/covenant/`, not a
`pyproject.toml`, which the [Trusted gate](#the-trusted-gate) refuses below the root. Nothing updates that lock
automatically (Dependabot's `uv` entry covers the root project). Whoever moves the pin updates it in that pull
request, as the script's docstring says. PyPI's `covenant` is someone else's project, so never install that.

The two are not equivalent. Known differences:

- A bump larger than the change class allows: `contract_check` refuses it, covenant accepts it. In a replay of the
  last 70 commits on main that touched contracts (835 contract changes, each as merged, unbumped and patch-bumped:
  2,505 judgements), the two agreed on 2,497; the other 8, all in commit `b7826d0b`, were of this kind.
- A custom property that `covenant.yaml` doesn't list: covenant refuses it, even with the right bump;
  `contract_check` has no such list.
- Only `contract_check` checks the earlier contract texts in `contracts/_history`, owner decisions, that
  configuration changes alone, and hub-served rules.
- covenant refuses every contract deletion and rename; `contract_check` only some.

To run it locally:

```bash
uv run --locked --script tools/covenant/covenant_versions.py versions --base origin/main
```
