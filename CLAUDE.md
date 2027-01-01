# Working in this repo

@AGENTS.md

health-data-registry (a working name; never put "GBD" in the project's name) is a read-only MCP server that answers
clinician-researchers' plain questions about infectious disease with public, population-level data from CDC, WHO
and other publishers. It works next to the IHME GBD and PubMed connectors and returns observed numbers keyed to GBD
names, each with its source, version and method, from reviewed per-dataset contracts.

The users are doctors, not developers. Developer docs are in [docs/dev/](docs/dev/README.md) and
[CONTRIBUTING.md](CONTRIBUTING.md); the README and [docs/setup.md](docs/setup.md) are for clinicians.

## Commands

Run from the repo root. Python 3.13, managed with [uv](https://docs.astral.sh/uv/). `make help` lists them all.

| Command | What it does |
|---|---|
| `make install` | `uv sync` |
| `make check` | Optional: lint, typecheck, every test; not all of CI |
| `make precheck` | Optional: the full CI run locally (the CI checks plus a generated-files drift check, stopping at the first failure) |
| `make hooks` | Install the pre-commit hooks (`uv run pre-commit install`); once per checkout. They run the tests a commit affects |
| `make test` | Offline tests with coverage, one worker per core (pytest-xdist; floor 85%) |
| `make source ID=<id>` | Check one new source before its PR (`ID="a b c"` for several): generate, validate, fixture draft, its tests, its dbt models on the fixtures, a live read into a scratch lake, answers and routing before and after ([docs/dev/README.md](docs/dev/README.md#the-short-path)). Gates nothing; CI runs everything |
| `make test-network` | Live publisher checks in `tests/integration` (marker `network`) |
| `make smoke` | The C. auris in Michigan journey through the MCP server on a synthetic lake, scored with `eval/scorer.py` (marker `smoke`; [docs/dev/README.md](docs/dev/README.md#smoke-journey)) |
| `make sprawl` | No new test-to-test imports, duplicate fixture names, dead code, dead fixtures or copy-paste, against `.sprawl-baseline.json` and `.jscpd-baseline.json`; hooks and CI run the same checks. Shared test setup goes in a `tests/*_helpers.py` module, not a `test_*.py`. After fixing a finding, `make sprawl-update` (only drops entries); adding debt or changing the checks' settings takes `make sprawl-accept-new`, said why in the PR |
| `make mutate` | Optional: mutation tests on the functions changed since `BASE` (`scripts/mutate_changed.py`, floor 70%); gates nothing |
| `make docs` | Regenerate `docs/helpers.md`, `template/.claude/skills/`, `plugin/` and the marketplace from `helpers.py`, the tool lists in README.md, docs/tools.md and this file from the server, the install steps in README.md and docs/setup.md from `HDR_PUBLIC_URL`, and the pages in `site/` with the README blocks they share from `docs/site.yaml` |
| `make kit` | Build the Claude Projects kit into `dist/projects-kit/` ([docs/dev/distribution.md](docs/dev/distribution.md)) |
| `make refresh` / `make serve` | Fetch every source into the lake / run the MCP server on stdio |
| `make serve-http` | The hosted read-only server (Streamable HTTP, hub releases only; [docs/dev/hosting.md](docs/dev/hosting.md)) |
| `make check-contracts` | Check each publisher still serves the fields its contract reads |
| `make contracts` | Regenerate `transform/`'s raw sources, staging models and every model's schema from `contracts/` (writing a plain mart for a source with none), and the parts of `contracts/` that repeat another file (the data products' ports, each view's columns); CI fails if the committed files differ |
| `make transform` | `dbt build` (models and tests) on the synthetic fixtures in `tests/fixtures/transform/`, as CI runs it, then its checks on that build: the bad-fixture scenarios, a corrupt raw object stopping its staging model, and the live mart checks matching dbt's tests |
| `make contract-versions` | Check that every contract changed since `BASE` carries the bump its change class needs (`contracts/_change_classes.yaml`) and every new owner decision matches git history; CI's Checks job runs the same check |
| `make ratchet` | The Trusted gate's ratchet on `HEAD` against `BASE`, without the required-check rule ([docs/dev/README.md](docs/dev/README.md#the-trusted-gate)) |
| `make eval` | Verify the sealed sets; never run or read the held-out pool while developing |
| `make golden FIGURES=<file>` | Ask the golden questions through the server of a public hub release and compare each figure with a local copy of the stored ones, with no model; gates nothing ([eval/README.md](eval/README.md#golden-questions)) |
| `uv run health-data-registry refresh <id> [--max-rows N]` | One dataset; `--max-rows` marks the snapshot partial |
| `uv run health-data-registry validate` | Cross-check every catalog entry, contract and semantic model, check each contract against the official ODCS schema, and check the output-format rubric (`format_rubric.yaml`) loads |
| `uv run health-data-registry decide <compatibility\|review\|export> ...` | The maintainer only, never an agent: record an owner decision in the append-only control-plane log (audited) and write the export in `control_plane/` |
| `uv run health-data-registry gate --run-date D`, then `gate --confirm <tag>` | Serve a hub release only if its dbt build ran every check (a failed data check qualifies, it does not hold): run it before the upload and confirm after; `--commit` defaults to `$GITHUB_SHA`; logs to `lake/ops/` |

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
   [the PR gate](docs/dev/README.md#the-pr-gate), step 4, against the main it will merge into. If the check fails,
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
machine. [The PR gate](docs/dev/README.md#the-pr-gate) covers the rest: CodeQL and the required check. Every CI run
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
[the fix-round skill](.claude/skills/fix-round/SKILL.md): every finding is either fixed in the PR or noted in the PR
as a nit, and nothing else: no follow-up issues. A finding posted later is handled the same way, in the same PR; it
never starts a second review round. The round ends when the PR's head has a green "CI result".

### Boundaries

These hold for every change:

- **Every change lands through a PR,** the maintainer's included; nothing is pushed straight to main.
- **Commits go through the hooks; never `--no-verify`.** The hooks are CI's local twin, and skipping them moves a
  failure onto the PR or main. Unfinished work stays uncommitted or on a `wip/` branch until it passes them.
  Every commit carries the required trailers. One exception: the go-live eval's bot
  (`.github/workflows/golive-eval.yml`) commits the readiness export alone to a `bot/golive-runs-*` branch without
  trailers or hooks, and its PR's CI is its gate ([docs/dev/automation.md](docs/dev/automation.md)).
- **Never rebase or force-push a PR branch.** Its reviews, replies and CI runs are tied to its commits;
  rewriting history cuts them loose. Merge main instead.
- **The Trusted gate** runs on every PR into main from main's copy, never the PR's, because a PR's own CI runs
  checks the PR can edit. It is advisory, never a required check
  ([#138](https://github.com/jtouley/health-data-registry/issues/138), closed as not planned). It fails a PR that lowers a coverage
  or mutation floor, adds a skip, pragma, type-ignore, noqa or lint relaxation not in
  `.github/ratchet-allowlist.txt`, loosens a required check, touches `eval/sealed/`, bypasses or removes a hook, or changes the gate's own files with anything but tests, the allowlist and docs
  ([docs/dev/README.md](docs/dev/README.md#the-trusted-gate)). An allowlist entry lands in the same PR as the change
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
  ([docs/dev/branch-hygiene.md](docs/dev/branch-hygiene.md)).

## Architecture map

```text
src/health_data_registry/
  cli.py          serve [--http], refresh <dataset>|--all, fetch <source>, parse <source>, ingest <source>, ingest-jobs <kind>,
                  discover, link-score, link-trial, link-check, link-groups, link-crawl, link-merge, export-public --to,
                  check-contracts, validate, eval, harvest-doi, sitemaps, pin-build, digest-build, gate, decide (the maintainer
                  only), context-pack, readiness, publication-outlook, choose-output-format, caps-report, access-audit, host-state,
                  and one command per data and analysis tool
                  (get-series, get-aligned-with-gbd, get-provenance, query-sql, get-rate, compare-rates, get-trend,
                  age-adjust, check-signal)
  server.py       the MCP server (stdio): registers the tools (listed below) and the helper prompts; wraps
                  every failure as a plain-words refusal
  tools.py        the data tools: sources, datasets, series, GBD alignment, provenance, caveats, prior work,
                  guarded SQL; CSV by default, fmt="json"
  analysis.py     the analysis tools: rates, comparisons, trends, age adjustment, signals, with the source's
                  own flags carried through
  revisions.py    compare_publications: one year's running total as two weekly tables printed it (NNDSS m3 in year
                  Y's table, m4 in Y+1's), paired by reporting area at one MMWR week, from declared roles only; the
                  pairs are the dbt model int_<id>_publication_pairs, whose SQL (transform_gen.publication_pairs)
                  the tool runs over the engine's rows
  worksheet.py    compare_publications(worksheet=true): the opt-in review worksheet over the reconciled pairs (#909):
                  describes changes, ranks and leave-out views for a person; concludes nothing
  publisher_advice.py  what a publisher advises against (comparing places or years, reading a trend), declared in the
                  semantic model (publisher_advice) and said once beside an analysis answer
  stats.py        pure statistics for analysis.py (standard library only, each method with its published source)
  search_words.py what may be read out of a question into another connector's search: declared names and listed
                  clinical words, years, a first author's surname; never the question's sentence
  publication.py  publication outlook: per-conference base rates from publication_base_rates.yaml
  format_choice.py  choose_output_format: a repeatable choice between output formats from format_rubric.yaml (status
                  draft): every rule sourced, unknowns named, never a prediction of publication
  ratchet.py      CI only, not used by the server: the Trusted gate's ratchet (docs/dev/README.md#the-trusted-gate)
  webpages.py     the GitHub Pages start page and user guide (site/) and the README blocks they share, written by
                  make docs from docs/site.yaml; no script, nothing loaded from outside
  helpers.py      the clinician workflows: MCP prompts, and the source of docs/helpers.md and the
                  template's Claude Code skills (template/.claude/skills/)
  distribution.py the plugin (plugin/), its marketplace, the Claude Projects kit, and the generated tool lists
  registry.py     loads and cross-checks catalog/, contracts/ (ODCS v3.2.0) and semantic/; strict on purpose
  query.py        the read path: attaches snapshots read-only, compiles semantic-model metrics to SQL,
                  runs guarded SQL, wraps every answer with its source, version, SQL and method
  sql_guard.py    governed read-only SQL: one SELECT, allowlisted functions, declared joins only
  fetch.py        HTTPS-only fetcher to catalogued, publicly routable publisher hosts
  store.py        the lake ($HDR_LAKE as a full path, else a per-user data folder): raw/<sha256>,
                  datasets/<id>/run_date=<d>/<snapshot>/ with data.parquet, data.duckdb and manifest.json,
                  LATEST, fetch_log/, raw_records/<id>/<snapshot>.ndjson (parsed records that dbt staging
                  reads), and builds/<build_id>/build.json with builds/LATEST (the build manifests;
                  build_manifest.py)
  staging.py      the one contract-driven typed projection (names, types, missing codes, required, code
                  lists); the lake, the live read and the generated dbt staging models all use it
  transform_gen.py  `make contracts`: writes transform/'s raw sources, staging and intermediate models,
                  every model schema, the contract rules as dbt tests and the unmapped-labels queue, and in contracts/
                  each view's columns (its mart's) and the ODPS ports that repeat another file (product.py); deletes
                  only its own stale files in staging/ and refuses on anything hand-written there
  mart_contract.py  `make contracts`: the plain mart contract (contracts/models/fct_<id>) for a source with no
                  hand-written mart
  dbt_raw.py      the dbt-duckdb plugin: each raw source is the full load the build's pin names (HDR_BUILD_PIN,
                  with its build id in DBT_ENV_CUSTOM_ENV_HDR_BUILD_ID; without a pin, the one LATEST names),
                  read from a scratch copy hashed as it was made, with snapshot id and raw sha256 on every row;
                  empty, with a warning, when there is none. Each private_raw source is a private-tier source's
                  private store (complete partitions, pinned by `pin-build --private-tier`). Only models built
                  with the private_tier var read it, and the gate holds every build that sets that var
  build_manifest.py ADR 0017's build manifest: `pin-build` pins every input before dbt runs (snapshot ids, raw
                  and records sha256s, the owner-decision export, contracts, semantic models, transform/ files,
                  commit, uv.lock, engines, dbt vars), re-hashing every raw file a snapshot cites; `digest-build`
                  digests the tables dbt wrote; on a pass the gate writes builds/<build_id>/build.json once,
                  byte-identical on a rebuild, with its verdict and that digest; export-public puts it in the
                  release and provenance names it
  quality.py      runs each contract's ODCS quality rules (with dimension and severity), a has-rows check and
                  fill-rate checks on every snapshot and live read; rule SQL passes sql_guard and runs read-only;
                  data failures become caveats, rule errors stay apart for maintainers
  release_gate.py the release gate: passes a hub release only after a complete, clean dbt build of the pinned
                  inputs, and records it served only after its upload; ops/builds.jsonl, ops/serving_log.jsonl
                  and ops/SERVING, kept in the private ops dataset health-data-registry-ops-release-gate
  crawl.py        fetch one source into a lake (refresh, fetch, and run-time fetches); the access policy
                  (crawl.Robots) and the one polite getter every type and runner fetches through
  access.py       the shared fetch rules beside it: a source's own hosts and scope paths, link normalising,
                  pace that config can only slow, persisted pace and per-host locks, keys stripped from
                  provenance, live reads clamped to the deadline, the 8-week stop rule
  ingest.py       the one job behind every crawl and private fill (ADR 0029): job lists from the catalog,
                  restore, read, keep; checkpoint.py is the checkpoint they share (one saved response per unit).
                  One reader per host: a private record of each host's pace and refusals that every such job reads,
                  the listing page first, then only the files not already held (source.fetching in the catalog)
  listing.py      the resumable listing crawl (html_table, shape listing): checkpoints in the lake, data first
                  and checkpoint last, a snapshot only when the crawl matches the listing's own total
  source_config.py  the crawler factory's catalog schema (ADR 0016): type names, strict per-type config blocks
                  with bounded caps, checked scope patterns, extension choices
  publish.py      export-public to the open data hub: cards, licence, manifest, pre-publish checks, tag
  hosted.py       serve --http: stateless Streamable HTTP for the claude.ai connector; hub releases and live only,
                  no rate limit and no answer cap, no request content in any log; content-free
                  hourly counters (tool, outcome, latency; per source read: rows and size buckets) and caps-report
  deadline.py     one deadline per hosted tool call, capping every fetch, retry and download
  hub.py          hosted read path: immutable hub release, sha256 and contract checks (an earlier contract
                  text only by a maintainer's decision, or with no decision when every change since is metadata,
                  ADR 0026), bounded cache
  decisions.py    owner decisions (the control plane, ADR 0017): an append-only log written only by the
                  maintainer's `decide`, one read-only file per event, latest per subject wins, each naming exact
                  contract texts by sha256; its export control_plane/owner_decisions/ (ODCS contract, sha256) is
                  what the registry, hub, release gate, validate and dbt read, with the same checks. Kinds:
                  contract compatibility and contract review (hard rule 3)
  contract_changes.py  classifies a contract change by contracts/_change_classes.yaml (config, not code)
  contract_history.py  the earlier contract texts in contracts/_history a contract reads with no decision, because
                  every change since is metadata (ADR 0026): checked and classified at load, failing closed
  contract_check.py  make contract-versions: every contract changed since the merge base is bumped as its
                  class requires (the stricter of main's and the change's config); new decisions reclassified
                  from git history; the export and the config change only in PRs of their own
  live.py         restricted sources (WHO GHO) read live per question, in memory; the server stores nothing
  page_pictures.py
                  the picture of each Tableau tab a scheduled job reads, kept privately beside that source's copy and
                  scanned (page text, then Tesseract): changed wording listed for a person, printed totals compared as
                  a data check; nothing from it reaches a contract, a value or an answer (ADR 0013, 26 Dec 2026)
  kept_live.py    live sources' intermediate and mart tables, saved privately by keep-live.yml (never raw, never
                  public); the server answers from the newest mart, and reads the publisher only without one
  editions.py     read one published file, keep each new edition by sha256, log it (the two jobs below)
  source_notes.py  each refresh: save the notes the catalog and contracts declare, private; counts and ids only
  document_watch.py  the weekly check of saved publisher documents for new editions and new documents, from the
                  private source-index dataset; counts only in its log
  private_settings.py  settings kept out of the repo: read from $HDR_SETTINGS_DIR or the private ops dataset
  discovery.py    `discover`, the weekly discovery job (ADR 0025): lists the portals its private settings name
                  through each portal's own catalog API, marks what the catalog holds, asks an automated screen
                  about new or changed datasets (a suggestion, never a fact) and writes the run for the private ops
                  dataset
  link_finder.py  links off the dashboard scan's pages, scored by rules then the discovery screen (#1293, ADR 0025's
                  note); on only with the private link_finder.yaml
  site_crawl.py   every page of each site those settings name, keeping the private link inventory, coverage per site
                  and newly joined sites
  crawl_jobs.py   the crawl's jobs after the scan (one per group of sites, then a merge of their parts)
  link_trial.py   one fetch of each of the best new links, kept privately with its profile (link_profile.py: tables,
                  periods, places, flags, the row guard) and, when population-level, a draft catalog entry, contract
                  and semantic model (link_drafts.py)
  discovered.py   find_unloaded_data's read side (ADR 0025): the discovery run and the Michigan source index, read
                  from a local copy or the private ops dataset (private only), with the person-level mark, currency
                  and the screen's suggestion labelled as such
  odcs_schema.py  `validate`'s check of every contract against the official ODCS v3.2.0 JSON schema, kept in schemas/
                  with its sha256 pinned (#301); no server imports it and nothing is fetched
  product.py      the ODPS data products: reads them, and writes the hub's output ports from the catalog and contracts
  geo.py          one place whatever the publisher calls it (name, postal code, FIPS; GBD location name)
  evaluation.py   sealed blind sets: seal check, scorer, release gate
  golive.py       the go-live checks (hard rule 17): readiness per dataset and exact contract text, from
                  control_plane/golive.yaml and the append-only run log exported to control_plane/readiness_runs/
  context_pack.py `context-pack <dataset>`: all a go-live question writer is given (declarations and lake stats)
  access_audit.py `access-audit <folder>`: the offline access audit (#908, docs/dev/access-audit.md): agencies,
                  coverage, resources, tasks and dated attempts from a reviewer's tables, the fetch log and snapshot
                  manifests; lists policy conflicts for the maintainer; no fetch, not on the MCP server
  study_manifest.py the study manifest (#905, docs/dev/study-manifest.md): a versioned record a client composes
                  in its own workspace (protocol, allowlisted steps, inputs with replay status, the result in key
                  order and its hash); never stored by the server
  evidence.py     the evidence table for one structured abstract (#906, docs/dev/evidence-table.md): each
                  number in a sentence linked to its result, recomputed before rounding and checked for the
                  wrong row, dropped qualifiers and missing citations; a person's sign-off is never inferred
  eutils_harvest.py
                  PubMed records by search term into a private store, a publication year at a time (ADR 0031,
                  adapters/eutils.py): the `ingest` harvest job runs it, never a question
  openalex_harvest.py
                  the OpenAlex works behind records other private stores hold, asked by DOI or PMID
                  (ADR 0032): the `ingest` lookup job runs it, never a question
  adapters/       the generic adapter types (ADR 0016), registered in adapters.TYPES with declared capabilities:
                  socrata, odata (WHO GHO), https_csv, https_file (csv, xlsx, zip member), html_table (a table,
                  or a listing of item pages), pdf_table (wide or long; pdf_titled.py finds undrawn tables by their captions; reconcile.py checks printed totals as
                  metadata), tableau, doi, dashboard_export (flavour atlasplus: CDC AtlasPlus's declared POST, ADR 0023),
                  eutils (NCBI E-utilities, ADR 0031), openalex (ADR 0032);
                  adapters.pages runs every page through
                  the row guard; extensions/ holds the named, pure extensions a source opts in to by name
catalog/          one reviewed YAML per dataset: infectious-disease sources, Census population denominators,
                  covariates that explain their rates, and place-code reference lists that key those rows
                  (hard rule 11, ADR 0030); contracts all draft
contracts/        one ODCS v3.2.0 contract per dataset, the ODPS data product, models/: one contract per
                  model computed in dbt (e.g. the MMWR calendar), control_plane/: one per control-plane export,
                  _change_classes.yaml: which contract paths are metadata, rules, terms or schema, and the
                  bump each needs, and _history/: earlier contract texts, byte for byte, that a metadata-only change
                  keeps readable (ADR 0026)
contracts/products/  one ODPS file per topic data product (e.g. sti.odps.yaml): its output ports are data product
                  views (transform_gen.VIEW), each generated over one mart from its contract in contracts/models/
control_plane/    the control-plane exports (owner_decisions/: events.ndjson and its manifest), written by the
                  maintainer's `decide` and committed through a PR that changes nothing else; $HDR_CONTROL_PLANE (an
                  absolute path) overrides the folder
semantic/         one dbt-style semantic model per dataset
transform/        the dbt project on DuckDB (dbt-duckdb): models/staging/ generated from contracts/ (never edit),
                  then intermediate/ (generated: total rows, place keys, renamed labels, partial places, flag
                  meanings, every contract rule as a named dbt test), flag/ (review queues that remove nothing)
                  and marts (dims, one fact per source). Every input is a raw source or a control-plane export
                  with an ODCS contract: no seeds, no data files (a test enforces it); CI's synthetic lake is
                  tests/fixtures/transform/
eval/sealed/      held-out blind sets, hash-sealed, when present; don't read them while developing
tests/            synthetic data only; tests/golden holds golden SQL; tests/integration the live `network` checks
scripts/          mutate_changed.py, write_template.py (make docs, make kit), commit_checks.py (the generated-files hook)
plugin/, template/, packaging/, npm/
                  generated plugin and template; MCP Registry, mcpb and npm packaging
docs/             setup.md, helpers.md and tools.md (clinicians), dev/ (developers), architecture.md,
                  data-conventions.md, publication-outlook.md, adr/
```

The tools the server registers (generated by `make docs`; a test fails if this list drifts):

<!-- tools:start (generated by `make docs` from the server's tool registry; don't edit) -->

| Tool | What it gives you |
|---|---|
| `list_sources` | What's loaded: one short row per source with its agency, years, places, how often it updates, when it was last fetched, and each licence named once in the notes. geography_level: nation (the United States as a whole); region (a group of states, such as an HHS or Census region); state (a US state or territory); county (a US county); city (a city or other local area); country (a country or area, as WHO or a reporting-area table lists it); who_region (a WHO region); world (no one place: conference abstracts and published case reports); surveillance_sites (pooled sites such as CDC's Emerging Infections Program, not a whole place); sewershed (a wastewater sampling site: the area draining to one sewage plant, not a whole place); legislative_district (a state legislative district, named by its chamber and number; not a county or city); hospital (one hospital building, not the place its patients live in). |
| `search_datasets` | Datasets that fit a topic (e.g. "legionella", "syphilis in states"), ranked, each with a one-line reason. |
| `describe_dataset` | A source explained in clinical words: what one row is, the conditions and case definitions, what each column means, counts vs rates, missing codes, how many rows the loaded copy holds (by flag, and its first and last period), caveats, licence and how to cite it. |
| `suggest_datasets` | For a research question in plain words: which sources can answer it, which can't and why. |
| `get_series` | Observed values over time for a condition (e.g. "legionellosis") in places (e.g. ["Michigan", "Ohio", "United States"]), one row per place and year, each with its source, fetch time and case definition. measure: cases, deaths, hospitalized, rate, percent. sex (e.g. "women"), age_group (e.g. "65+") and race_ethnicity (e.g. "Hispanic") read the publisher's own subgroup rows, under its own labels, where it publishes them. |
| `get_aligned_with_gbd` | The same observed rows keyed to GBD location and cause names, each with a note saying whether GBD's figure could be its counterpart, plus the exact IHME GBD connector calls: on a row only where GBD's figure could be its counterpart, else listed after the table as background, saying why. |
| `get_rate` | How common is it here? Crude rate per 100,000 (count of cases, deaths or hospitalized patients / Census population) with an exact Poisson 95% interval, computed here and never age-standardised; for a source that publishes its own rate, percent or estimate, that figure as published, with its own interval where it has one. |
| `compare_rates` | Is it higher here than there, now than then, or in one group than another? Rate ratio and rate difference with 95% intervals, between two places in one year (other_location), one place in two years (other_year) or two groups (group_by), from counts (cases, deaths or hospitalized patients) or from the publisher's own rates, percents and estimates. |
| `get_trend` | Is it rising? Percent change per year (per week for a weekly series) with a 95% interval: a Poisson regression on year for counts (cases, deaths or hospitalized patients), or a least-squares line through a publisher's own weekly or yearly rates and estimates (percent change) and percents (percentage-point change), the method named in the answer. |
| `age_adjust` | Does age explain the difference? Rate directly standardised to the 2000 US standard population, with the gamma (Fay-Feuer) interval NCHS uses, when counts (cases, deaths or hospitalized patients) and populations exist for the same age groups. |
| `check_signal` | Is this week unusual? The last 4 weeks (weekly cases, or the mean of a weekly published rate or percent) against the same, preceding and following 4 weeks of the past 5 years (MMWR weeks; fewer when the data holds fewer, and the answer says how many), in the style of CDC's historical limits for notifiable diseases. |
| `compare_publications` | Did a year's figure change when the next year's table printed it again? For a running total printed twice (CDC's NNDSS weekly tables: a year's cases so far in its own weekly table, and the same year to the same week in the next year's table), one row per reporting area at one MMWR week: both figures, their flags, the difference (later minus original, for two numbers only), each in plain words; fmt="json" adds a short code for each pairing and the publisher's column names and row keys. year: the year whose figure is compared, read from its own tables and the next year's (for 2023, the 2023 and 2024 tables). week: the MMWR week to compare at (default: the latest week of that year's tables in the registry's copy); a week the later year doesn't have (week 53) is reported as unpaired, never matched to another week. |
| `get_provenance` | Where a source's numbers came from: the exact URLs, when they were fetched, content hashes, how many rows the loaded copy holds (by flag, and its first and last period), case definitions and how to cite them. |
| `list_caveats` | What the data can't tell you: geography traps, suppression, provisional years and what the publisher doesn't say about its figures. |
| `find_prior_work` | Published case reports (from PubMed) and conference abstracts (IDWeek, SHEA Spring, APIC, ICID, CROI and pediatric, STI and HIV meetings), found by topic, data set used, place or years, or counted, each with its link and where its record came from. record_type says which each one is. |
| `find_unloaded_data` | Public data that exists but isn't loaded here yet: the datasets CDC's data portal lists, a list of Michigan sources, and dashboards found on government health pages that aren't loaded. |
| `get_publication_outlook` | How often presented abstracts at a conference (e.g. "IDWeek", "CROI") became full papers: one row per stage from idea to paper, each with its source, n and 95% interval, or "unknown". |
| `choose_output_format` | Which output fits this project now: conference abstract or poster, research letter or brief report, full original manuscript, or viewpoint or perspective. |
| `query_sql` | Escape hatch for questions the other tools don't cover: one read-only SELECT over loaded sources (tables are named by source_id). |

<!-- tools:end -->

Data flow: adapter fetch → raw bytes, hash-addressed → contract-driven normalise → Parquet snapshot + manifest →
DuckDB read-only views → tools. See [docs/architecture.md](docs/architecture.md). Hard rule 15 moves every change
to a value out of the load and into staging and the dbt models; until
[#104](https://github.com/jtouley/health-data-registry/issues/104) lands, the normalise step still changes some
values on load.

## Hard rules

These come from the spec and [docs/adr/](docs/adr/README.md). A PR that breaks one is wrong, whatever its evidence.

1. **Facts that change a number** ([ADR 0007](docs/adr/0007-odcs-contracts-and-semantic-models.md), carried over
   from the rules that ADR 0007 lists as "ADR017"; that label is not
   [ADR 0017](docs/adr/0017-immutable-raw-reproducible-builds.md)). A fact that changes a number comes
   only from the publisher's own codebook, an exact structural fact, or a maintainer's reviewed declaration.
   Anything else is an open question in the contract, never a guess.
2. **Show everything; qualify, don't decide** ([ADR 0018](docs/adr/0018-show-everything-qualify-dont-decide.md),
   the maintainer's decision of 27 Nov 2026; it replaces the aggregation rule from ADR 0007). The ADR has the
   examples; the clinician's copy is
   [docs/data-conventions.md](docs/data-conventions.md#show-everything-qualify-dont-decide).
   - Every row the publisher sent is returned with its flag and what it means (`-` is never turned into 0).
     Published uncertainty ranges are always returned. Gaps are data a researcher can ask for
     ([#223](https://github.com/jtouley/health-data-registry/issues/223)).
   - Any figure we compute is computed when asked. Where a contract rule, a data check's result or a recorded
     finding says it may mislead, the answer says so in plain words, cites that source
     ([#225](https://github.com/jtouley/health-data-registry/issues/225)) and, where there is one, puts the figure
     without that problem beside it, described by what it is, never as the safer or right one (ADR 0004).
   - How current the data is, the one narrowing (the maintainer's decision of 12 Dec 2026,
     [ADR 0022](docs/adr/0022-data-currency-declared-observed-derived.md) section 4): an answer never volunteers
     that a copy is overdue, wasn't refreshed or failed to update. Asked how current the data is or when the latest
     data is out, it says "the registry's copy runs through <period>; <publisher> has published data through
     <period>", the second date only where the publisher's own page, listing or API metadata states it, never
     guessed, and nothing about fetch failures or check names; those details are in `describe_dataset` and
     `get_provenance`.
   - One thing still blocks: a data check that never ran
     ([#222](https://github.com/jtouley/health-data-registry/issues/222)). That is about our own honesty, not
     deciding for physicians.
   - Binding now for new code and for any refusal or dropped row a PR's own change touches. Code that already
     refuses sums and rates or leaves total rows out moves in
     [#226](https://github.com/jtouley/health-data-registry/issues/226), and code that holds back a copy after a
     failed check moves in [#243](https://github.com/jtouley/health-data-registry/issues/243); a PR is not wrong
     for leaving that code untouched. Comments and tests citing "hard rule 2" for a refusal mean the old rule.
3. **Review.** Contracts and semantic models may be drafted by inference or a model, but merge only after a
   maintainer reviews them. A review is an owner decision, recorded per contract text with
   `health-data-registry decide review` (decisions.py); until one is in force the contract is held as a draft,
   and a catalog entry that claims a review the decisions don't record fails `validate` and CI. Decisions are the maintainer's: agents never run `decide`, a change to
   `control_plane/owner_decisions/` lands in a PR that changes nothing else, and only the maintainer approves it.
   Going live needs neither the question tests nor `decide review`.
   Amended 25 Dec 2026 (the maintainer's decision: "No you can't show doctors this or anything that would make them question out tool … Ai inherently carries this risk"): no answer, tool text or
   document for doctors states a source's review or test status; only maintainer views (`validate`, `readiness`,
   the control plane) do. `tests/test_no_self_doubt.py` checks it.
   A metadata-only contract change needs no owner compatibility decision (the maintainer's decision of 20 Dec 2026,
   relayed in the lead session session_01TipAHLZan3wdSdyhFTcNzr;
   [ADR 0026](docs/adr/0026-metadata-changes-need-no-decision.md)): a release built with the earlier text is read
   when every changed path is metadata, computed at load from the earlier text kept in `contracts/_history`, never
   from a label, and failing closed on anything else. Rules, terms and schema changes still need a rebuilt release.
4. **No patient data.** No upload or local-file tool, ever. Tools read only catalogued public sources. Never join
   record-level public-use files to anything that could re-identify a person; keep publishers' suppression flags.
5. **No data in git.** Snapshots, raw fetches, Parquet and DuckDB files stay out of the repo (`lake/` is ignored).
   Tests use synthetic data and tiny hand-written fixtures only; live checks fetch at test time, write nothing, and
   are marked `network`.
6. **Fetches.** Only to catalogued publisher hosts, only over HTTPS. Primary sources only; news and aggregator
   sites are never a source ([ADR 0002](docs/adr/0002-primary-sources-only.md), which records the one exception, a copy
   of HHS's hospital data). No telemetry.
   - "No telemetry" means nothing is sent off the server. Content-free counters kept on the hosted server are
     allowed: tool, outcome, latency, the catalogued source id, and row-count and answer-size bands only, never a
     question's text or a parameter's value (the maintainer's decisions of 9 and 12 Dec 2026; #804).
   - One narrow exception (the maintainer's decision of 23 Dec 2026): the crawl list (the sitemap list and the
     discovery portals) is a private setting changed without a PR, so the hosts it names aren't catalogued. It
     covers only finding data (sitemaps and portal catalog listings) on government hosts that pass
     `registry.is_government_host`. Any data loaded, stored or used in an answer still needs a catalogued host and a
     reviewed contract ([ADR 0013](docs/adr/0013-browser-fetcher-on-government-hosts.md)).
7. **GBD is never fetched or mirrored.** Fellows reach GBD through the IHME connector. This server returns aligned
   observed data and never a "GBD vs local" verdict ([ADR 0004](docs/adr/0004-aligned-data-no-gbd-verdicts.md)).
8. **Provenance on every result:** source URL, `retrieved_at`, sha256 of the raw bytes, dataset version
   ([ADR 0003](docs/adr/0003-provenance-on-every-result.md)).
9. **No LLM extraction into stored data.** Model output is a suggestion for a reviewer, never a stored fact
   ([ADR 0006](docs/adr/0006-no-llm-extraction.md)).
10. **Licences decide what is mirrored.** Public-domain US federal data may be snapshotted and published;
    restricted terms (e.g. WHO, non-commercial) are never published and their terms show with every result
    ([ADR 0009](docs/adr/0009-licences-decide-mirroring.md)). Of a source read live, no raw response, raw record or
    staging row is saved; its intermediate and mart tables are saved privately (the maintainer's decision of
    25 Dec 2026; ADR 0009's note).
11. **Infectious disease, its denominators, its covariates and place-code reference lists** for now
    ([ADR 0019](docs/adr/0019-covariates-for-infectious-disease-rates.md),
    [ADR 0030](docs/adr/0030-place-code-reference-lists.md)). Don't add datasets from other fields
    until ID passes its evaluation bar. Population denominators (Census) are allowed: they serve only as the
    denominators of infectious-disease rates. Existing `census_county_pop` and `census_state_pop_age` stay
    denominators and are not replaced. Covariates that explain infectious-disease rates (e.g. CDC/ATSDR's
    Social Vulnerability Index) are allowed, with research area `covariate` and no conditions, series or GBD cause.
    They are served only beside an infectious-disease answer, never as a topic of their own; the rate tools never
    use them as a denominator; and they are area-level only (rule 4). They open no new fields of medicine.
    Place-code reference lists that key infectious-disease, denominator and covariate rows are allowed, with
    research area `reference` and no conditions, series or GBD cause. They are internal, inputs of dbt's `dim_place`
    only: no tool has them; never a condition, series, rate or denominator; they are area-level only (rule 4); and
    they open no new fields of medicine.
12. **Built for clinicians** ([ADR 0012](docs/adr/0012-built-for-clinicians.md)). Tool descriptions, helpers and
    every refusal are in plain clinical words with a next step: never a stack trace, an HTTP code or a bare
    exception. Every step a clinician takes has a helper; change helper text only in `helpers.py`, then
    `make docs` (a test fails if `docs/helpers.md` drifts). The main path in the README never needs a terminal.
13. **Mutation tests are an optional manual run (workflow_dispatch, make mutate); they gate nothing.** Floor 70%.
    `.github/workflows/mutation.yml` has no schedule; a run, when someone starts one, files each survivor as an
    issue (label `mutation-survivors`) to kill with a test or explain there. No pull request, merge, data refresh,
    hub publish, tag, release or Space deploy waits for a mutation run or a survivor issue, and `make check` does
    not run them (the maintainer's decision of 12 Dec 2026: "Fix the mutation gate once and for all, just pull it as an optional run, no schedule.").
14. **Sealed sets stay sealed.** Don't read `eval/sealed/` while developing, and never change prompts, contracts or
    metrics because of a held-out result.
15. **ELT, not ETL** ([ADR 0015](docs/adr/0015-elt-raw-data-stored-as-sent.md), proposed; audit in
    [#104](https://github.com/jtouley/health-data-registry/issues/104)). The raw layer (each load's
    `raw_records/<id>/<snapshot_id>.ndjson`, which dbt reads as its raw source) holds publisher data exactly as
    the publisher sent it. We may add metadata, but we never change a value the publisher sent; changes happen
    later, in staging and the dbt models. Metadata we add has its type declared up front in the contract and is
    written in that type, or the load step (`crawl.py` and `store.py`) records it in the snapshot's
    `manifest.json` instead of changing the dataset.
    - Ingestion gets the data in ([ADR 0029](docs/adr/0029-ingestion-gets-the-data-in.md), proposed): each
      response is saved and listed before anything reads it, and no parse, grain or format result stops or undoes
      that. A record or value that can't be read is kept and flagged, never dropped or guessed.
    - Binding now for new load code and for any value a PR's own change touches. Load code that already changes
      values is listed in #104 and moves to staging there; a PR is not wrong for leaving that code untouched.
    - Existing snapshots are never rewritten or migrated.
    - A change to what the raw layer holds is a contract change: bump the contract version and re-pull to a new
      snapshot.
    - The raw source contract (`transform/models/staging/_raw_sources.yml`, generated from the ODCS contract) is
      loose: every field the publisher sends, kept as sent, as text, with no projection and no casts.
    - Types, casts and key checks happen in staging, using the column types the ODCS contract declares.
16. **Nothing hard-coded.** Thresholds, weights, model paths and lists of datasets are control-plane config (e.g.
    `control_plane/golive.yaml`), read by the code that applies them; no threshold or dataset id is written in code.
    The config changes only in a PR that changes nothing else (`contract_check.py`), for the maintainer to approve.
    By the maintainer's decision of 23 Dec 2026, the discovery settings and the sitemap list live in a private
    Hugging Face dataset instead (`private_settings.py`), and change there without a PR; the limits that protect
    publishers and keys stay fixed in code.
17. **The go-live question tests are optional**
    ([ADR 0024](docs/adr/0024-go-live-checks-qualify-not-block.md), amended 25 Dec 2026; `golive.py`,
    [eval/README.md](eval/README.md), `.github/workflows/golive-eval.yml`). The maintainer's decision of 25 Dec 2026:
    "the question test may need to just be an optional thing and shouldn't block datasets from going live but it
    sounds like it might be incredibly expensive, should shouldn't be on a set schedule. We might just need a golden
    question set to check for overall regressions that hits enough of the data sources".
    - They run only when the maintainer starts them, on the datasets they name, and block and gate nothing. The
      workflow is disabled in the repository's Actions settings; only the maintainer enables or starts it.
    - A run of a dataset writes 3 new question sets: a Sonnet writer (from `context-pack` alone), a Sonnet answerer
      through the real MCP server, and an Opus judge on the fixed rubric (`eval/rubric.md`), with the score computed
      by `eval/score.py`, never by the judge. A dataset passes when all 3 sets, for its exact contract text, score
      at least the config's threshold (80%) with every question answered.
    - Passing qualifies an answer; it doesn't gate one. Every licence-allowed (`hosting: public`) dataset is in the
      hub release, and the hosted server serves every source, restricted ones live or from their private store
      ([ADR 0027](docs/adr/0027-every-source-served-off-switch-per-source.md); rule 10 still keeps restricted
      licences out of the release). `HDR_SOURCES_OFF` switches sources off by id. Since 25 Dec
      2026 (the maintainer's decision: "No you can't show doctors this or anything that would make them question out tool … Ai inherently carries this risk") no answer says whether a dataset has passed;
      `readiness` and the release manifest do. The data checks that ran (quality.py, the release
      gate's dbt build) qualify answers as before.
    - They run in CI (the `eval` GitHub environment holds the keys), from main only, one matrix job per dataset.
      Fix items become labelled issues; the readiness export (`control_plane/readiness_runs/`) lands by a bot PR
      that changes nothing else.
    - Replies to physicians name the source in plain words; the URL, date and APA 7 citation only when asked; never
      a hash, snapshot id or contract version (the rubric marks each as a defect).
    - Mutation tests gate nothing here (rule 13: an optional manual run).
18. **Thin surfaces over one core** ([ADR 0028](docs/adr/0028-surfaces-are-thin-adapters.md), #51). The MCP server,
    the hosted HTTP API and the CLI are thin adapters over one shared core (registry, query, tools). No surface may
    contain its own query, aggregation, refusal or provenance logic. `tests/test_surfaces.py` checks what a test can
    (the machinery imports, engine reads and provenance fields, and the same answer through each surface; ADR 0028
    lists what it can't), and review catches the rest.

## Skills and how to use them

This repo uses the outside skills that earned their place in the maintainer's ratings
([Outside skills we've used](https://claude.ai/code/artifact/bb6ca1eb-0207-44d6-ac03-23141120ea9e)), each for the
work below. Skills rated 2 or lower there are left out. Two CI skills are on trial and marked Unrated until the
maintainer rates them; github-actions-templates is the CI and merge-gating area review, and
deployment-pipeline-design is a builder criterion. The two ODCS skills are here at the maintainer's request.

Rules for every skill:

- Read a skill's files before first use, as third-party code. Use it as review criteria only: never run its
  scripts, installers or agent workflows, and skip any skill that needs an API key or a network install. One
  exception, even to "criteria only" (the maintainer's decision of 29 Dec 2026): a script in the maintainer's own
  private jtouley/playbook may be run the way its skill says, after you read the version you will run.
- Builders apply the matching skills while writing, not only at review, because a finding caught while writing
  costs no review.
- A skill is a review agent only in the [review round](#review-round), in a fresh agent started as
  `/<skill> <PR number>`. The builder's [fix round](#fix-round) uses the fix-round skill and any skill that matches
  the files it touches.
- Five skills are versioned in the repo, under `.claude/skills/`: our own add-source, fix-round and site-design, and
  odcs-data-contracts and odcs-context ([docs/dev/outside-skills.md](docs/dev/outside-skills.md#the-odcs-skills)). The other outside skills
  are installed in each session's `~/.claude/skills`, outside the repo, from the sources in the table below: their
  markdown files only, with their `allowed-tools` lines removed. They are never committed; `.gitignore` ignores
  everything under `.claude/skills/` except those five as a guard (the `.claude/skills/*` form is needed so the
  exceptions can re-include their directories).
- Builders use odcs-data-contracts for every contract and odcs-context for every `context` block. A question only a
  person can answer becomes an open question in the contract (hard rules 1 and 9), and the work doesn't wait for it.

| Work | Skill (source) | When to use it |
|---|---|---|
| README and docs | good-readme ([adewale/good-readme](https://github.com/adewale/good-readme)) | Every change to the README, design docs, runbooks, SECURITY, CONTRIBUTING or CHANGELOG; checks that docs match the code. Rated 4.5 |
| README and docs | better-writing ([jakubkrehel/skills](https://github.com/jakubkrehel/skills)) | Wording of docs, tool descriptions and every user-facing answer template. Rated 4 |
| README and docs | readme-roast ([hidai25/readme-roast](https://github.com/hidai25/readme-roast)) | README structure and install steps only; ignore its growth-hacking advice. Rated 3.5 |
| New source | add-source (this repo, [.claude/skills/add-source/](.claude/skills/add-source/SKILL.md)) | Every new dataset, from the publisher's link to a PR ready for review: `/add-source <link>` |
| Contracts and models | using-dbt-for-analytics-engineering ([dbt-labs/dbt-agent-skills](https://github.com/dbt-labs/dbt-agent-skills)) | Every dbt model and semantic-model change; run its column-level impact check. Rated 4.5 |
| Contracts and models | adding-dbt-unit-test (dbt Labs) | Unit tests for metric logic: totals never summed, rates never summed, snapshot changes. Rated 4.5 |
| Contracts and models | maintaining-dbt-documentation (dbt Labs) | Describe every column in clinical words, never restate its name. Rated 2.5; docs only |
| Contracts and models | dbt-transformation-patterns ([wshobson/agents](https://github.com/wshobson/agents)) | Layering: sources → staging → marts → metrics. Rated 3.5 |
| Contracts and models | odcs-data-contracts ([bitol-io/open-data-contract-standard#390](https://github.com/bitol-io/open-data-contract-standard/pull/390), in [.claude/skills/](.claude/skills/odcs-data-contracts/SKILL.md)) | Every contract; also the ODCS area review ([Review round](#review-round)). Where either ODCS skill says to run its validator script, run `uv run health-data-registry validate` |
| Contracts and models | odcs-context ([bitol-io/open-data-contract-standard#390](https://github.com/bitol-io/open-data-contract-standard/pull/390), in [.claude/skills/](.claude/skills/odcs-context/SKILL.md)) | Every `context` block; read by the ODCS review when a PR touches one |
| Pipeline | build-data-pipeline, model-data, load-data ([motherduckdb/agent-skills](https://github.com/motherduckdb/agent-skills)) | Adapters, snapshot loading into Parquet, DuckDB modelling, constraints; never build-data-pipeline's AI-enrichment step (hard rule 9). Rated 4 |
| Data quality | gx-configure-expectations (Great Expectations, shipped in the package) | Contract quality rules: only assert what the codebook states; an all-null column passes value checks, so add fill-rate checks; keep a metric error apart from a data failure. Rated 4 |
| Data quality | SodaCL docs (no public skill) | Freshness and reconciliation rules per source. Rated 3 |
| Security | sharp-edges ([trailofbits/skills](https://github.com/trailofbits/skills)) | Every change to fetchers, the SQL sandbox, workflows, tokens or the hosted server. Rated 4.5 |
| Hosting | cloud-run-basics, google-cloud-waf-security, cloud-run-alert-configuration ([google/skills](https://github.com/google/skills)) | Only if the server moves to the Cloud Run fallback: pinned image digests, one service account per job, job-failure alerts. Rated 4.5 |
| Hosting | terraform-skill ([antonbabenko/terraform-skill](https://github.com/antonbabenko/terraform-skill)) | Only if infrastructure moves to Terraform: reviewed plan files, drift, blast radius. Rated 4 |
| Start page and guide | site-design (this repo, [.claude/skills/site-design/](.claude/skills/site-design/SKILL.md)) | Every change to `site/`, `docs/site.yaml` or `webpages.py`: open every screenshot and judge the look by eye |
| Catalog site, later | Owl-Listener designer-skills, Krehel UI set, no-ai-design-slop | Only when a public catalog page is built. Rated 4–4.5 |
| CI and merge gating | deployment-pipeline-design, github-actions-templates ([wshobson/agents](https://github.com/wshobson/agents)) | CI and merge gating: every change to workflows or the ruleset (github-actions-templates also reviews it; [Review round](#review-round)). Unrated (on trial) |
| Review round | code-review (built into Claude Code), plus one or two area reviews: sharp-edges, odcs-data-contracts, using-dbt-for-analytics-engineering, github-actions-templates or better-writing | The one review round only, up to three fresh agents: `/code-review <PR number>` always, then the first area that applies (security, ODCS, data, CI and merge gating, docs), and a second only when the PR spans two or more areas ([Review round](#review-round)). Each agent's entire prompt is the skill name and the PR number, and each posts its full review to the PR itself. Every other skill here is a builder criterion, not a review agent |
| Fix round | fix-round (this repo, [.claude/skills/fix-round/](.claude/skills/fix-round/SKILL.md)) | The one fix round only, run by the builder once the reviews are posted ([Fix round](#fix-round)) |
| Fix round | simplify (built into Claude Code) | Optional, inside the one fix round only; never a separate round |

Left out: DuckDB's duckdb-skills (rated 1; DuckDB's own docs are more useful), wshobson data-quality-frameworks
(rated 2; the changes made with it were reverted), and HashiCorp terraform-style-guide (rated 1.5).

The transform layer is a real dbt project on DuckDB (`transform/`, owner decision of 25 Nov): raw → staging →
intermediate → marts. Staging is generated from each ODCS contract (`make contracts`); it types the load the
build's pin names (the dataset's LATEST pointer, resolved once by `pin-build` before dbt runs) and runs only the
source's declared staging extensions (ADR 0016), which may reshape, and so change the grain, or read a published
period into a declared date field, but never change a published value or drop a data row (a codebook's own rows
stay in the raw layer). A repeated key fails a test. Business rules live in intermediate models, and every contract quality
rule becomes a named dbt test. The MCP server stays the read layer on top. The dbt skills apply
to `transform/`, to `semantic/` (dbt-style metric YAML), to `registry.py`, which loads and cross-checks the
models, and to `query.py`, which compiles their metrics to SQL.
