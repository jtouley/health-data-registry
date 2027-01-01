# Automation: GitHub Actions and Hugging Face

Every crawl, refresh, check and publish runs on GitHub Actions; the data and the hosted server live on Hugging
Face. The repository is public, so standard GitHub-hosted runners cost nothing. Nothing here needs a server of
our own.

| Workflow | What it does | Schedule (UTC) | Writes to |
|---|---|---|---|
| [`refresh.yml`](../../.github/workflows/refresh.yml) | Fetches each public source in its own job, keeps a failed one at its last good pull, then publishes and tags one immutable `release-<date>` | Tuesday 06:17 | Public dataset `jtouley/health-data-registry`; private raw archive; an issue on failure |
| [`crawl-croi.yml`](../../.github/workflows/crawl-croi.yml) | Indexes CROI abstracts at CROI's robots.txt crawl delay, in slices of ~4.7 h | 00:23, 06:23, 12:23, 18:23 daily | Three private datasets (state, metadata, text) |
| [`crawl-doi.yml`](../../.github/workflows/crawl-doi.yml) | Harvests each DOI-published conference in the catalog (IDWeek, SHEA, APIC, ICID and others), one job per conference | Wednesday 03:41 | One private dataset per conference |
| [`crawl-openalex.yml`](../../.github/workflows/crawl-openalex.yml) | Looks up in OpenAlex the works behind held abstracts and case reports ([OpenAlex lookups](#openalex-lookups-crawl-openalexyml), ADR 0032) | 07:23 daily | Two private datasets (works, lookups) |
| [`keep-live.yml`](../../.github/workflows/keep-live.yml) | Reads each source that is read live and keeps its intermediate and mart tables privately (`ingest --scheduled`), never raw | 08:41 daily and after each Space deploy; each source when due | One private dataset, a folder per source |
| [`fill-private.yml`](../../.github/workflows/fill-private.yml) | Reads a private-store source's pages a place at a time (`fill-private`), at 10 s a page; today MDHHS's STI tables (the maintainer's decision of 11 Dec 2026), its STI trends tables and its HIV tables | The 17th to the 23rd of each month, 09:13 (night in US time), after the 17th only what is left; and after a Space deploy for the copies the new release doesn't read | One private dataset per source |
| [`fill-dashboards.yml`](../../.github/workflows/fill-dashboards.yml) | Reads the dashboards whose catalog entry has `history` into dated private copies (`fill-private --if-due`); today five Detroit dashboards, weekly, and MDHHS measles, daily (the maintainer's decision of 23 Dec 2026) | 09:23 daily | One private dataset per source |
| [`sitemaps.yml`](../../.github/workflows/sitemaps.yml) | Takes a weekly copy of the seed sitemaps named in the private settings, with the week's diff | Monday 04:43 | Private dataset `jtouley/health-data-registry-ops-sitemaps`; an issue when refused |
| [`document-watch.yml`](../../.github/workflows/document-watch.yml) | Re-reads saved publisher documents for new editions and their linking pages for new documents ([Weekly document check](#weekly-document-check-document-watchyml)) | Wednesday 02:23 | Private dataset `jtouley/health-data-registry-ops-source-index`, folder `documents/`; an issue when it fails |
| [`dashboard-scan.yml`](../../.github/workflows/dashboard-scan.yml) | Opens the health pages the settings file names and records Tableau, Power BI and ArcGIS dashboards; with link settings, records, scores and trial-pulls their links ([Link finder](#link-finder)); finding one never loads it | Monday 07:07 | Private dataset `jtouley/health-data-registry-ops-source-index`, folders `dashboards/` and `links/`; an issue when it fails |
| [`discovery.yml`](../../.github/workflows/discovery.yml) | Lists each portal's official datasets from its own catalog API, marks the ones the catalog holds, and asks the automated screen about each new or changed one ([Dataset discovery](#dataset-discovery-discoveryyml), ADR 0025) | Monday 03:41 | Private dataset `jtouley/health-data-registry-ops-source-index`, folder `discovery/`; an issue when it fails |
| [`pages.yml`](../../.github/workflows/pages.yml) | Checks the pages in `site/` (axe accessibility rules in light and dark, no sideways scroll at 320 px, broken links), then on main deploys the committed folder to GitHub Pages. `make docs` writes the pages from [docs/site.yaml](../site.yaml). Gates nothing and is not a required check | Pull requests and pushes to main that change the pages or their checks; by hand | GitHub Pages (once the maintainer sets Settings > Pages > Source to GitHub Actions) |
| [`deploy-space.yml`](../../.github/workflows/deploy-space.yml) | Syncs `space/` to the Space that hosts the MCP server | Only on a release tag `vX.Y.Z` on main that passed CI: a pushed tag, or a tag `release.yml`'s manual run creates, which then starts it on that tag | Space `jtouley/health-data-registry-mcp`; the issue "Space deploy failed" on failure |
| [`verify-main-ci.yml`](../../.github/workflows/verify-main-ci.yml) | The one check before the release, the Space deploy and the hub publish: the commit is on main and CI passed on it on a push to main (and, for the release and the deploy, the ref is a `vX.Y.Z` tag) | Never on its own; called by `release.yml`, `deploy-space.yml` and `refresh.yml` | Nothing |
| [`drift-check.yml`](../../.github/workflows/drift-check.yml) | `check-contracts` against every publisher, opening or updating an issue on failure; re-enables the scheduled workflows | Friday 05:37 | Issues; workflow enabled state |
| [`golden.yml`](../../.github/workflows/golden.yml) | Asks the golden questions of a public hub release, with no model ([eval/README.md](../../eval/README.md#golden-questions)): compares with the stored figures, or records figures checked against the publishers; gates nothing | After each successful `release.yml` run on a `vX.Y.Z` tag, after each `refresh.yml` run on main that published a release, and by hand on main | Private dataset `jtouley/health-data-registry-ops-golden` (record only); the job summary; the run is red when a figure differs, can't be checked or isn't recorded |
| [`crawl-report.yml`](../../.github/workflows/crawl-report.yml) | Reruns only the failed jobs of the weekly crawls, then reports which sources were pulled on time and why the others weren't ([Crawl retry and report](#crawl-retry-and-report-crawl-reportyml)) | Retry: hourly at :47; report: Thursday 13:23 | The crawls' own runs; the issue "Weekly crawl report" |
| [`branch-hygiene.yml`](../../.github/workflows/branch-hygiene.yml) | Archive-tags, verifies, then deletes inactive and finished branches; tags a merged PR's head ([branch-hygiene.md](branch-hygiene.md)) | 03:41 daily; when a PR merges | Tags `archive/<branch>/<date>`; branch deletes; the tracking issue |
| [`cflite_pr.yml`](../../.github/workflows/cflite_pr.yml) | ClusterFuzzLite: builds the Atheris harnesses in `fuzz/` and fuzzes what the change reaches, 5 minutes in all, shared among the harnesses it reaches (at least 75 seconds each; the Thursday batch run is the deep one) | On pull requests that touch a module a harness imports (directly or not), `fuzz/`, `.clusterfuzzlite/`, `.dockerignore` or the workflow itself | Run artifacts only |
| [`cflite_batch.yml`](../../.github/workflows/cflite_batch.yml) | ClusterFuzzLite: fuzzes every harness for about 30 minutes each and keeps the grown corpus | Thursday 02:53 | Run artifacts only (the corpus) |
| [`covenant-versions.yml`](../../.github/workflows/covenant-versions.yml) | Runs `covenant versions` beside the contract-version check and shows both verdicts. Advisory: nothing waits for it, and `contract_check` stays the gate ([covenant beside the contract-version check](README.md#covenant-beside-the-contract-version-check)) | Pull requests into main that change `contracts/`, `covenant.yaml`, `tools/covenant/`, `control_plane/`, `contract_check`'s code or the workflow | The job summary |
| [`routing.yml`](../../.github/workflows/routing.yml) | The routing check: ranks each question's expected datasets on two commits and fails if any ranks lower; DEV on pull requests, DEV and the sealed set on main ([eval/README.md](../../eval/README.md#the-routing-check)) | 05:23 daily; on pull requests and pushes to main that can affect routing; never by hand | The job summary; one comment per failed run on main on the issue "Routing check failures on main" |
| [`golive-eval.yml`](../../.github/workflows/golive-eval.yml) | The optional question tests of hard rule 17, for the datasets named ([Go-live eval](#go-live-eval-golive-evalyml)) | Manual dispatch only, by the maintainer, on main; disabled in Actions settings until they enable it | Private ops eval dataset; issues for fix items; a bot pull request with the readiness export |
| [`sealed-test.yml`](../../.github/workflows/sealed-test.yml) | Runs and scores the sealed TEST set on a commit of main, or lists the TEST items a catalog change touches; aggregates only ([eval/README.md](../../eval/README.md#running-test-in-ci)) | Manual dispatch only, on main, in the `eval` environment, with `decrypt TEST` typed to confirm; release milestones only | The job summary; an intent comment before each decrypting job and one comment per run that reached the decrypt step, on the issue "Sealed TEST use log" (pinned as `USE_LOG_ISSUE` in `eval/sealed_run.py`) |
| [`check-crawl-keys.yml`](../../.github/workflows/check-crawl-keys.yml) | Checks the `crawl` environment's API keys (Census, Socrata, OpenAlex), one request per publisher, and that the Hugging Face token its jobs get can reach their datasets, changing nothing; never prints a key or a dataset name ([README](README.md)) | Manual dispatch only, on main, in the `crawl` environment | Nothing |
| [`mutation.yml`](../../.github/workflows/mutation.yml) | Mutation tests on every function changed on main since the last green run, with the 70% floor ([Manual mutation tests](README.md#manual-mutation-tests)) | By hand only, on main (no schedule; another branch fails the run) | One issue per originating PR or commit with survivors (label `mutation-survivors`) |
| [`live-checks.yml`](../../.github/workflows/live-checks.yml) | The live publisher checks (`make test-network`), each failed check retried once ([Nightly live checks](#nightly-live-checks-live-checksyml)) | Daily 04:13, and by hand | One tracking issue while any check fails (label `live-checks-failing`), closed on the next green run |
| [`issue-triage.yml`](../../.github/workflows/issue-triage.yml) | Labels a new issue `needs-triage` unless it already has a type, an area and a priority label, and applies the `type: ...` and `area: ...` an issue form's dropdowns chose (only the options that form offers, one of each; never `type: security`, a priority or a status from an issue's text). Issues another workflow opens with `GITHUB_TOKEN` never start it | When an issue is opened, except by a workflow | Labels on that issue. A failed run leaves the issue unlabelled and fails visibly (`::error::`); re-run it from the Actions tab |

CI runs only what a change can affect, with one required check, "CI result" ([CI](README.md#ci)). CodeQL, Scorecard
and npm-publish are described in their own files. Mutation tests block nothing: release, the Space deploy and the hub
publish never wait for them (hard rule 13).

Every action is pinned to a full commit SHA. Every workflow's top-level token is `contents: read` or narrower
(`check-crawl-keys.yml`, `sealed-test.yml`, `branch-hygiene.yml` and `issue-triage.yml` have `permissions: {}`); `issues: write` is granted only to the jobs
that open, label, update, close or comment on an issue (the routing check's notify job: one comment per failed run on main; the live checks' `report` job; discovery's `report-failed` job) or write the sealed TEST use log, `actions: write` only to the keep-alive job and `actions: read`
only to the verify job `verify-main-ci.yml` runs for the release, the Space deploy and the hub publish, the sealed TEST workflow's inputs job and the routing check's plan job (to check the
`eval` environment allows main only), the two fuzzing jobs (to read earlier runs' corpus artifacts), and the manual mutation run's plan job (its last green run). The ClusterFuzzLite actions are pinned by SHA too, but they pull OSS-Fuzz's runner images by their
`v1` tag inside the action, which a workflow can't pin. Every checkout drops its credentials, and no workflow pushes to
git; only `branch-hygiene.yml` writes refs, through the API (`contents: write` on its sweep and pull-request jobs). Each source has its own concurrency group, and no scheduled workflow's group cancels a running job. The PR
fuzzing group (`cflite_pr.yml`) is the exception: a newer push to the same PR cancels the
fuzzing run it supersedes. `HF_TOKEN` is set only on
the steps that talk to Hugging Face, never job-wide, so dependency installs, the browser and the crawlers'
parsers never see it. Before every upload to a private or ops dataset, `python -m health_data_registry.naming
assert-private <repo>` checks that the repo is a private or ops dataset of `HDR_PRIVATE_HF_OWNER`, creates it
private if it is missing, and refuses unless Hugging Face reports it private (`hf upload --private` is ignored
for a repo that already exists).

## Guarded until another pull request merges

Two workflows are on main before the code they run. Each checks for that code first and, until it is there,
ends green with a notice and does nothing. Each starts working on its next run after the other PR merges.
(`crawl-doi.yml` and `crawl-croi.yml` were guarded too.)

| Workflow | Waits for | Check |
|---|---|---|
| `sitemaps.yml` | `browser_fetch.py` (browser fetcher, `feat/michigan-tableau`) | the module imports; until then it uses plain HTTPS, which some hosts refuse from cloud servers, so expect the "Sitemap refresh blocked" issue |
| `deploy-space.yml` | `space/` (the hosted server) at the release tag | `space/README.md` exists at the tag |

## What each workflow does

### Weekly refresh (`refresh.yml`)

1. **plan** lists the sources whose catalog entry says `hosting: public`. That field defaults to `private`,
   and `hosting: public` is refused for a licence that doesn't allow redistribution. WHO GHO and other
   restricted sources are never fetched here; `keep-live.yml` reads them.
2. **fetch** runs one job per source, shown as `Host group (<host>) / Fetch (<source>)`, with `fail-fast: false`, so one
   broken publisher doesn't stop the others. `plan` groups the sources by host (a Socrata source is a group of its
   own, since many share one API portal) and `fetch` calls `fetch-sources.yml` once per group, which runs the
   group's sources one at a time, so our pace for a host holds across sources. "Re-run failed jobs" reruns only the
   sources that failed. On main each job takes the source's failure streak from the hand-off bucket
   (`streaks/<source>.json`) before the fetch, and keeps or removes it afterwards, so that 8 weeks of continuous
   failure makes the source dormant: it is then not asked, and the release holds its last good pull until someone
   deletes that file. Each job starts from an empty lake, fetches fresh from the publisher, checks that the publisher still
   serves every field the contract reads, and hands its lake to the later jobs through a private Hugging Face
   bucket (below). A full load of a Socrata source is also compared with the publisher's own row count (under the
   source's filter) and last-change time, asked once its pages are in (`crawl._read_checked`). If the count differs
   or the table changed after the read began, the
   source is read once more; if the second read doesn't match either, or fails, the load is kept with a note that
   gives both counts ("The publisher counted ... rows for this source"). When the publisher's count can't be read,
   nothing is compared and the job log says so. To look into a note, compare the source's `landing/` lists, one per
   read, with the publisher's count link. A blocked or failed load is handed on too, under `blocked/`: the raw archive keeps it for a
   maintainer to inspect, and it is never built, published or kept as a last good pull. Nothing is restored from
   the Actions cache, and `setup-uv` caching is off. On main it waits for **verify**; a run of another branch
   fetches and checks only, with no token, and hands nothing on.
3. **raw** uploads the raw publisher bytes (`raw/<sha256>`), fetch logs and parsed raw records with their load
   metadata (`raw_records/`) to the private dataset `<owner>/health-data-registry-ops-raw-archive`
   ([naming.md](naming.md)). They never go in the public release. It waits for
   **verify**, and fails if the token is missing or that dataset is public.

   **last-good** (main only) takes, for each public source with no new pull in this run, its last published pull
   from the bucket (`scripts/last_good.py`). That covers a publisher that was down and a run that asked for only some
   sources. Only the publish job writes it, after the release is uploaded, so a pull the gate held is never used. One made under an
   earlier contract is rebuilt under the current one from the pull's own raw bytes (`raw/<sha256>`), with no
   network: a new snapshot with the same URLs, hashes and retrieval dates, so it never looks freshly fetched, whose
   manifest names the snapshot it came from (`rebuilt_from`). The build's checks and the release's file checks run
   on it; the publisher is not asked, so `check-contracts` does not. It is pulled again instead, and the run stops
   if that fails too, when the rebuild can't be done: a check fails, a saved file is left unread, or the raw records
   would differ from the kept ones (hard rule 15). Some sources always need their publisher for this: a Socrata
   source whose contract adds, drops or renames a source field (its `$select`, and so its address, changes), one
   whose type follows redirects itself (only the last address is saved), and a listing. A kept pull the row guard
   flags as person-level (hard rule 4) is left out of this release with a warning; nothing is deleted and the run
   goes on ([ADR 0029](../adr/0029-ingestion-gets-the-data-in.md)).
   The kept pull goes through the same build, tests and gate as a new one, and its
   own retrieval date shows in every answer. A source with no published pull that no published release ever held
   data for has never been published: it is left out of this release, which lists it without data, and the others
   are published. The run's log always names it in a warning; the failure issue names it too only when a job of the
   run failed. It is added at the next refresh that downloads it. The run stops, and nothing is published, when a
   source some release did hold has no pull to fall back on, when no source has a pull at all, or when the bucket or
   a release can't be read. The list goes to the build as `HDR_LEFT_OUT` and is pinned with the dbt vars: only for
   those sources does a value rule over an empty model warn instead of holding, the gate records their failed checks
   as warnings, and it holds a build whose list differs from the publish job's or names a source the lake has a load
   of.
4. **verify** (main only) checks through the GitHub API, with `verify-main-ci.yml`, that the
   run's commit is on main and that CI passed on it, so the publish never runs code CI didn't pass. If CI on
   main hasn't finished for that commit yet, it fails, the publish is skipped and the failure issue opens: re-run
   the failed jobs once CI is green. If the hourly API allowance is used up, it waits and asks again for up to half an
   hour, then fails; any other answer it can't use fails it at once.
5. **publish** (main only, in the GitHub environment `hub-publish`) runs once **last-good**, **transform** and
   **verify** passed. It checks that each public source not left out has a snapshot, merges the per-source lakes, runs `validate`
   (a condition label the catalog doesn't list, compared as answers show it, only warns here: the data check issue
   names the source, and dbt's `flag_unmapped_labels` queues the label),
   stages the release locally (all pre-publish checks, including that every
   snapshot has rows and each data file has exactly the rows its snapshot's manifest records), then runs `export-public --to hf://datasets/<repo>`, which tags the hub
   commit `release-<date>`. `export-public` stops before uploading if a check fails, never moves a tag, and
   publishes a correction for the same date as `release-<date>.2`. A release holds
   every public source, new or kept, but those **last-good** left out. The upload's commit also deletes, from the hub's main branch, the folder of any
   catalogued source this release doesn't carry (one that has moved to a private store, for example), but only a folder
   whose own `manifest.json` a release wrote; earlier tags still hold it. `export-public` also compares each source's row count with the last release's
   (`publish.row_drop_since`): a copy with far fewer rows (`row_drop_warn_fraction` in
   `control_plane/ingestion.yaml`) gets a note in every answer and stops nothing. The count before the drop is kept in
   the source's release manifest (`rows_before_drop`), so the note stays until the rows come back. Nothing is
   compared when the last release can't be read (the log says so) or when the source's contract has changed since
   in how it reads the source. Without a token, the job fails, so the week is never reported as
   published, and nothing is recorded as served.

   Before publishing, the **release gate** judges dbt's run record from the **transform** job, which pins the build
   (`pin-build`: each source's `LATEST` load and its sha256, with every raw file it cites re-hashed, the contracts,
   the commit, `uv.lock`, the engines and the dbt vars) and runs `dbt build` on exactly the pinned loads, outside
   the `hub-publish` environment (so dbt and its dependencies never share a job with the publish token). Its one
   secret is on the step that takes the lake from the bucket, before any third-party code; set
   `HF_HANDOFF_READ_TOKEN` to make that a read-only token. `digest-build` then writes a content digest of every table dbt wrote. The job hands over only
   `build-pin.json`, `build-outputs.json`, `run_results.json` and `manifest.json`, as an artifact. dbt runs with
   the pin's build id, which it writes into its run record. The gate pins again from the publish job's own
   checkout, lake and installed dbt and DuckDB, re-hashing the raw files again, and holds the release unless the
   two pins match, if the code had uncommitted changes, if the run record names another build id or none, if the
   digest of the tables is missing, names another build or dbt run, or lacks a table dbt built, or if the run was
   not a plain `dbt build` of the whole project (vars, a selection, `--empty`, `--sample` or deferral on its command
   line). A pass records the digest in `build.json`, which is never rewritten, so a later run of the same build id
   that wrote other tables is refused as a conflict (#538). `gate --confirm` compares the digest file with that
   record again, which catches a swapped file, not changed tables: the tables themselves are digested once, in the
   transform job, and confirm runs after the upload.
   On a pass it writes the build manifest, `builds/<build id>/build.json` (the pinned inputs and the verdict,
   never rewritten), and points `builds/LATEST` at it; a hold writes none and removes `builds/LATEST`.
   `export-public` publishes that file in the release as `build.json` and refuses a build that read other
   snapshots than the ones it publishes. Each build manifest is kept under `builds/` in the private ops dataset,
   and the kept ones are restored before the gate runs, so a kept manifest is never replaced. The gate also
   holds the release unless every model, seed and snapshot built, at
   least one test ran, nothing was skipped, every check ran and every unit test passed. An error-severity data check
   that ran and failed doesn't hold it: the gate records it, answers carry it, and **report-failed-checks** opens
   the issue "Data checks failed in the weekly refresh" the same day (`HDR_CHECKS_QUALIFY`,
   `transform/macros/qualify.sql`).
   A pass records only the verdict. After `export-public` has uploaded the release, `gate --confirm <tag>`
   records the exact tag it created (`release-<date>`, or `release-<date>.N` for a correction) as served and
   swaps `SERVING` to it, a record for audit only: the hosted server never reads it, and picks
   its release from the hub's own tags (`hub.py`). The gate's state (`SERVING`, `builds.jsonl`, `serving_log.jsonl`) is restored at
   the start of the job from, and kept at the end (after a hold too) in, the private ops dataset
   `<owner>/health-data-registry-ops-release-gate`, checked with `naming assert-private` both times. A failed
   restore fails the job, so an empty state never overwrites the real one. Not an Actions artifact: artifacts
   expire, and a later run can't read an earlier run's artifacts without a broader token.
6. **report-failure** opens the issue "Weekly refresh failed", or comments on the open one, whenever any job
   fails, so a source that wasn't pulled always has an issue. `crawl-report.yml` retries it within hours.

**The hand-off bucket.** The repository is public, so anyone signed in to GitHub can download a workflow's
artifacts. No raw bytes, raw records or lake ever go into one. The jobs pass the lake through the private bucket
`<owner>/health-data-registry-ops-refresh-handoff` (`handoff.py`): `runs/<run id>/` for the run in hand and
`good/<source>/` for each source's last published pull. A bucket is public unless made otherwise, so it is created
private and every push, pull and delete first checks that Hugging Face reports it private. The **clear** job empties
the run's folder when every job succeeded; after a failure it stays, so the failed jobs can be re-run, until the
next run clears it. A test over the workflow files lists every path any workflow uploads or caches.

`good/` starts empty. Until a source has been published once from it, a failed fetch of that source holds the
release.

To pull one source, or a few, at any time: run the workflow with their ids in the `source` input, separated by
commas. It pulls those, keeps every other source at its last good pull, and publishes. Name every source you want in
one run: refreshes run one at a time, and GitHub keeps only one waiting, so a third run cancels the second.

### Crawl retry and report (`crawl-report.yml`)

`scripts/crawl_slo.py` reads the crawls' own runs, so a crawl that never started counts as a miss. Its settings are in
`control_plane/crawl_slo.yaml`, and it never blocks a release. There a workflow's `sources` can be catalog fields and
their values (`{private_store: records}`), so the report follows the catalog.

- **Retries happen at three levels.** Within a request, the fetcher waits for the publisher's `Retry-After`, or else
  backs off 2, 4, 8 ... seconds with jitter. Within a job, `health-data-registry fetch`, the check of one named source
  (`check-contracts --source`) and a hand-off upload are tried again after each of `crawl.retry_waits_s` in
  `control_plane/ingestion.yaml` (`retries.py`) when the failure may pass: no answer, a 5xx, or a publisher asking for
  a wait no longer than those. A block (401, 403, a 429 that persisted), a robots.txt rule, a changed table, a declared
  POST answered 500, 502 or 504 and any other refusal fail at once. Only a job that sets `HDR_RETRY_UNTIL` does this,
  as the refresh's `fetch` and `last-good` jobs do, an hour after they start: no try starts that would end later, so
  the hand-off runs inside the job's time limit. Across a run, the second pass reruns only the failed jobs, an hour
  after the run ended and then four hours after the rerun ended, up to three attempts in all. It leaves a run alone
  when a publisher refused one of its jobs (a block or a robots.txt rule). Each source already pulled is reused from
  that run, so the publisher isn't asked for it again.
- **The second pass looks every hour,** because GitHub starts scheduled runs up to a day late. It covers scheduled and
  manual runs of the last two days. It skips a run whose failed jobs a later run has passed, one that someone
  cancelled, and any crawl with a run under way or waiting. The CROI crawl runs daily and resumes from its own
  checkpoints, so it isn't retried.
- **On time** means that a source's fetch, and the job that keeps what was fetched, both passed in a run since the
  workflow was last due. Each due time comes from the workflow's own schedule, and one less than a day old doesn't
  count yet. For the weekly refresh the second job is the publish, so a held release counts against every
  source in it. A run of chosen years (CROI or DOI) says so in its
  title, and is neither counted nor retried. A CROI pass means one slice of the crawl ran, not
  that a year is finished, and the report says so.
- **The target** is that more than 99% of scheduled sources are on time. The error budget is the misses that target
  allows over four weekly reports.
- **The report** gives each miss's reason in the job's own words, the state of the other scheduled jobs, and the
  catalogued sources that no workflow pulls. The latest report is the body of one open issue, and each week's is a
  comment on it.

To run either part now: Actions, "Crawl retry and weekly report", Run workflow.

### The ingest job (`health-data-registry ingest`)

`crawl-croi.yml`, `crawl-doi.yml`, `fill-private.yml` and `fill-dashboards.yml` keep their own schedules and all run
one command (`ingest.py`, [ADR 0029](../adr/0029-ingestion-gets-the-data-in.md)). `ingest-jobs <kind>` gives each its
job list from the catalog, so a new source of a kind that exists needs no code and no workflow change. (The weekly
crawl report still lists its sources in `control_plane/crawl_slo.yaml`.)

`ingest <source>` restores the source's private stores and its crawl state, reads, and sends both back, every
`flush_every_units` responses or `flush_every_s` seconds and at the end. Each response is saved, then named in the
checkpoint (`crawl_state/units/<source>/`), so a run that stops goes on where it left off and asks for nothing
twice. A finished crawl forgets its units, so the next one reads the publisher again. A publisher error is tried
again in the same run after `retry_waits_s` (never after a refusal of this client), and again by the next run. The
run stops itself at `time_limit_s`, before the job's time limit. A listing crawl keeps its own walk, because it
must notice a changed total; a dashboard's saved read is never replayed. These limits are in
`control_plane/ingestion.yaml`. The crawl state is in `<owner>/health-data-registry-ops-ingest-<source>`, except
where `state_datasets` names another dataset.

### CROI crawl (`crawl-croi.yml`)

CROI is catalogued as config on the crawler factory (ADR 0016): `croi_abstracts_index` and `croi_abstracts_text`
are `html_table` listings with identical source blocks, so one crawl fills both private stores
(`private_listing.py`). CROI's robots.txt asks for 120 s between requests, and the catalog's `min_interval_s: 120`
is a floor (config can only slow the pace), so a conference year (about 1,400 requests) takes about 47 hours. The
crawl runs in slices: each run is one job that sends at most `max_requests` requests, retries counted (default
`listing_max_requests`, 140, about 4.7 h), under a 360-minute job timeout. Four slices a day finish a year in about two days.

Each run:

1. Ends at once, crawling nothing, unless it runs from main: only main's runs keep the crawl's pace and
   checkpoints, so a slice from another branch would cut CROI's 120 s delay short for the next main run.
   Then it checks the inputs. With no `HF_CRAWL_TOKEN` or `HF_TOKEN` secret the run **fails**,
   with an error in the log and a line in the job summary, since the state can't be kept between slices.
2. Restores the state from the private Hugging Face datasets (never the Actions cache, which evicts entries unused
   for 7 days): the crawl's own state from the ops dataset, and each store's rows and manifests from its own
   dataset. An unreadable or public dataset fails the run before anything is crawled.
3. Runs `health-data-registry ingest croi_abstracts_index --max-requests <n> [--years <years>]`. It reads
   robots.txt first and obeys its Crawl-delay and Disallow rules, holds the host lock (one crawler per host), and
   reads the years in order; a year already stored whole costs no request, and its rows are built again from its
   saved pages, so a parsing fix reaches it. Each abstract page's bytes are saved as CROI sent them and
   checkpointed before anything is read from them. When the request budget is spent it stops between two requests, prints "this
   slice is done; run the same command again to carry on" and exits 0; the next run resumes from the
   checkpoints. A year is stored as complete (its manifest says so) only when every abstract page CROI's listing
   counts for it has been saved. CROI orders its listing differently from one request to the next, so one walk of a
   year's listing shows only part of it; the catalog says so (`stable_order: false`), and the items every walk has
   shown are counted together until they equal the listing's total. A year can take several walks, over several
   slices; no saved abstract page is asked for again. The count can't see two changes made while the total stays the
   same: one abstract withdrawn and another added between walks, or one listed again at a new address. Such a year can
   be complete while it lacks an abstract and keeps one no longer listed, so recheck a year CROI is known to have
   changed. Until then, a slice that ends on its request budget, its time limit, a publisher
   error or a block stores the abstracts saved so far, with no further request, marked not complete and with the
   listing's total (`listing_total`); each later slice replaces that copy with a fuller one. It never replaces a
   complete year or a fuller copy, dbt never reads it, and answers say how much of the year it is. Nothing is
   stored this way when the layout changed or a page reads as one row per person. The one way a year is complete
   with pages lacking (#161): a listed page
   CROI answers with 404 or 410 doesn't hold the rest back. The manifest names it (`missing_pages`), answers from
   that year say how many are missing, and each later run checks the listing's total and asks for just those pages. A page that didn't parse in full never
   holds a year back: it is stored with its unread fields empty, and the job summary counts and names such pages,
   and item numbers two pages share, the day they are saved (the contracts' `every_page_parsed` and
   `one_page_per_abstract` quality rules count them too). A reply that isn't an abstract page (a challenge or error
   page) stops the run. Any other stop (a page that couldn't be read, a changed listing, a listing of 0) exits 1,
   with the reason in the log.
4. Writes what the slice did to the job summary.
5. Keeps the state while it crawls and at the end, even after a failure: the crawl's state to the ops dataset, and
   each store's `*.jsonl` and `*.manifest.json` to its own dataset
   ([#52](https://github.com/jtouley/health-data-registry/issues/52): the hosted server reads a year only with its
   manifest).

The names come from `naming.py` ([naming.md](naming.md)); `<owner>` is `HDR_PRIVATE_HF_OWNER` (default `jtouley`).

| Private dataset | Holds |
|---|---|
| `<owner>/health-data-registry-ops-croi-crawl` | `private/_crawl/` (the listing checkpoints, the pace and the raw pages read, which hold abstract text) and `fetch_log/` |
| `<owner>/health-data-registry-private-croi-abstracts-index` | Metadata rows (`year=<year>.jsonl`) and their manifests, read by the hosted server (`private.py`) |
| `<owner>/health-data-registry-private-croi-abstracts-text` | Abstract text and manifests. Private tier only; never in a public release |

Poster PDFs are outside the source's `scope_paths`: their links are kept, and they are never fetched.

**The public gate stays with the maintainer.** Every catalog entry has `hosting: public` or `hosting: private`
(the default). Only `hosting: public` sources are planned by the refresh and given data files by
`export-public`; its pre-publish check refuses data files staged for any other source. Both CROI entries are
`hosting: private` and stay so until a maintainer changes the index's in a reviewed pull request. Abstract text is
never public. Before an upload, `export-public`'s pre-publish check (`publish.private_leaks`) also refuses a release
when a staged file links into the private area, or holds abstract text from a private store on this machine: the
text whole, or an excerpt of 64 characters or more, with case, punctuation and spacing ignored. Cards and manifests
are read as text, and Parquet files by their cells. Only the stores' `abstract_text` column is searched. Its other
columns, such as titles, licence links and journal names, are metadata that public cards may print. Texts under 24
characters aren't searched. The text check runs only where the private stores or their hub cache are held: the
scheduled release on CI holds neither, so it checks links only. After staging, that job reports possible matches
(`python -m health_data_registry.private`): counts by file and source in its log, never the text, leaving out
phrases the catalog or contracts already hold. It reports only and stops nothing, because a false match on an
agency's or a system's name would cost a week's data.

When every year asked for is stored, the run says so; widen the catalog's listing years or disable the workflow.

### DOI conference crawl (`crawl-doi.yml`)

IDWeek (Open Forum Infectious Diseases supplements), SHEA, APIC and ICID publish abstracts with DOIs, so their
metadata can come from Crossref, OpenAlex or Europe PMC without crawling the conference sites. One job per
conference (`fail-fast: false`, its own concurrency group; 360-minute timeout) runs
`health-data-registry ingest <conference> [--years YYYY|all]`, which harvests into `$HDR_LAKE/private/<source>/`. The weekly run harvests each conference's
latest catalogued year; a manual run with `year` set to `all` harvests every verified year the catalog lists (the
first fill), or one year (a conference that doesn't list it skips it). A harvest that stops or runs out of time
keeps what it read and goes on from there next run. Only a run on `main` keeps anything. It keeps the year
partitions and their manifests (`*.jsonl`, `*.manifest.json`; the server reads a partition only with its manifest)
in the conference's private dataset, and the raw API responses beside the checkpoint. Nothing reaches the public
release.

The job fails, with the reason in its summary, when no `HF_CRAWL_TOKEN` or `HF_TOKEN` secret is set, when the
harvest stopped, or when a private dataset is missing and the token may not create it (`naming.assert_private`
reads an existing dataset and creates a missing one private only if the token allows).

### Dashboard fill (`fill-dashboards.yml`)

A catalog entry with `history` is a dashboard the publisher overwrites. `history.read_every_days` is its cadence,
`history.key` names what makes two rows the same figure, and `history.keep` says which rows answers read
(`latest_of_each`, `latest_read` or `every_read`). The job runs every day, one source at a time. It downloads the
source's earlier reads from its private dataset, runs `health-data-registry ingest <source> --scheduled` in
Playwright's image, and uploads what is new. A read that changed nothing adds its date to the newest read's
manifest. A changed one is written beside the earlier ones, which are never rewritten. Only rows as the dashboard
shows them are stored, with each page's sha256; raw answers aren't kept. A read that lacks a worksheet the newest
stored read has (or, for `latest_read` and `every_read`, has fewer rows in one) stores nothing and fails the job. A
data check the new read fails on its own is reported as a warning, and the read is stored. When no stored read can be
used (no store, not reached, or every read left out), the hosted server says its figures aren't loaded yet, and a
local install reads the dashboard live for that answer, without the history. A refused token or a store that isn't private refuses instead. A running server reads a dashboard's
store again after an hour.

After the read, the same run rebuilds the marts over that source's stored
reads (weekly COVID-19 totals, the change between measles reads) and saves each under `marts/` in the same private
dataset, with a manifest naming the reads it came from. `query_sql` computes the same SQL from the same reads. A
mart over two sources is saved in each one's dataset with that source's rows.

A source with `history.blocked` is left out of the scheduled run; a run by hand still tries it. It is never read
live: with no stored read, an answer says its figures aren't available here. The weekly crawl report doesn't cover
this workflow yet, because `control_plane/crawl_slo.yaml` doesn't list it (a change to that file goes in a pull
request of its own).

### Saved tables of live sources (`keep-live.yml`)

Daily at 08:41 UTC, and before and after each Space deploy (`deploy-space.yml` starts it), one job per source read live, one at
a time (several share a publisher host), and one run at a time. The jobs run the code of the release the hosted
server runs, not main: a copy is read only under the contract and compiled models it was built with. The plan job
asks the server's `/healthz` for its version (after a deploy it waits until that is the new one) and reads nothing
unless the tag's commit is on main; the workflow itself runs from main. A source main no longer lists is not read,
so removing one stops its reads at once; any other change to how a source is read, its pace included, applies from
the next release. To stop all reads now, disable the workflow. The browser image is main's, so after a Playwright
bump on main, sources read in a browser fail here until the next release. The workflow's commands, variable names
and tool pins are main's too, so a change to one of them must keep working with the released code. Before the
Space switches to a new release, `deploy-space.yml` starts a run with `ahead`, which takes the newest release tag
(no other is accepted) instead of asking `/healthz` and reads what has no copy that release reads, so the new server
has its copies from its first question; the served server passes those newer copies over. The deploy goes on if that
run fails, with a warning in its summary. Only the switch itself takes turns between deploys, so a run by hand or a
rollback goes straight through, and a pushed tag that one or a newer tag has overtaken is not deployed. GitHub keeps
one waiting run per concurrency group and drops the one before it, so the schedule's own run waits in another group
and reads nothing: it starts a read only when none is waiting.
Each run also writes each source's index (`index.manifest.json`): the newest copy of each contract text and
compiled models, with its read date. A listing and an answer both pick from it. Where a source has none yet, the
server looks at the newest few copies only (`control_plane/saved_copies.yaml`). Each runs
`health-data-registry ingest <source> --scheduled`, which reads the source only when its catalog's `refresh` makes
it due (weekly 7 days, monthly 28, quarterly 91, annual 365, irregular 7), or sooner where
`control_plane/ingestion.yaml` sets `crawl.live_copy_max_age_days`, through the server's live path, and saves
its intermediate and mart tables, never the raw response, in the source's folder of one private dataset
(`saved-live-tables` in the private naming); unchanged figures add no copy. Only from `main`. The job creates that
dataset private on its first run if its token may, else it fails naming it. The hosted server answers from the
newest saved mart, downloaded with `HDR_PRIVATE_HF_TOKEN` (ADR 0009's notes of 25 and 30 Dec 2026), and reads no
publisher itself.

### OpenAlex lookups (`crawl-openalex.yml`)

`ingest openalex_works` reads the DOIs and PMIDs the private stores named in its catalog entry hold, asks OpenAlex
for those not asked in the last `recheck_days`, many to a filter request, and writes the works and the lookups to
their own private datasets ([ADR 0032](../adr/0032-openalex-lookups.md)). It then asks for the later works of each
abstract's first author. It sets no spending limit: when OpenAlex
refuses because the day's allowance is used up, the run saves what it has, ends normally and says so, and the next run
carries on. The job log and summary give the run's counts: requests sent, the cost OpenAlex stated, the allowance it
last said is left, ids done and still waiting, and refused or failed requests by kind. The allowance is left out
when it can't be read or when the run stopped on it; reading it never stops a run.
The job runs on main in the `crawl` environment, which holds `OPENALEX_API_KEY` (a free key) and reads the Hugging
Face token.

A second step then builds the follow-on table from the two stores with dbt and keeps it privately; if it fails, the
last saved table stays and the stored answers are unaffected. Start the job by hand:

```bash
gh workflow run crawl-openalex.yml
```

### Private-store fill (`fill-private.yml`)

A private-store source whose models run in memory keeps the publisher's records, as read, in its own private
dataset. The job lists them from the catalog (`private_store: records`): today `mdhhs_sti_county` and the two
editions of MDHHS's HIV tables (`mdhhs_hiv_trends`, `mdhhs_hiv_trends_2015_2024`) and of its STI trends tables
(`mdhhs_sti_trends`, `mdhhs_sti_trends_2015_2024`), one PDF each, read in a browser, so the job runs in Playwright's
image: michigan.gov's terms forbid copying, and the maintainer decided on
11 Dec 2026 (#549), knowing that, to keep a private copy anyway, never published. One job per source
(`fail-fast: false`, 360-minute timeout, one at a time) runs
`health-data-registry ingest <source>`, which stores one partition per declared place
(`$HDR_LAKE/private/<source>/<partition>.jsonl` and its manifest), each written as soon as its pages are read, at
least 10 s between pages with the time saved before each request. A run that stops part-way keeps and uploads the
places it finished, then fails so the maintainer sees it; the next run uses the pages already saved and reads the
rest. The partitions and their manifests go to the dataset `naming.py` gives for that source, and the raw pages
beside the checkpoint. The server reads the store (local first, then the private dataset) and runs the source's models over
it in memory on each question, so the fill is the only steady reader of the publisher. A stored place is read while
every change to the contract since it was saved is metadata
([ADR 0026](../adr/0026-metadata-changes-need-no-decision.md)); after any other change it is left out, and the answer
says it was saved before the way the tables are read changed. So every run, monthly and by hand included, takes the
code of the release the hosted server runs, not main: a copy saved for a contract the server doesn't have yet could
not be read. A source main no longer lists is not read; any other change to how a source is read applies from the
next release. After each Space deploy (`deploy-space.yml` starts it, with the release's tag) the job waits for the
server to run that release, and reads a source only when its stored copy has a partition that release doesn't read,
or lacks one (`ingest --unread`). The same `--unread` run happens every day at 07:43 UTC, so a missing part loads
within a day and a store that is all there asks its publisher nothing. On both, an `unread` job first lists the
stores with such a part from their manifests (in the `crawl` environment, outside `publisher-reads`), and only
those are queued. A fill after a deploy that fails opens an
issue. Sources are filled one at a time,
and one run at a time. On a local install, a question about a place the store doesn't hold yet is read live for
that answer only and says so; the hosted server says the figures aren't loaded yet.

**One reader per host.** The fill's jobs run one at a time, in the concurrency group `publisher-reads`. It is shared
with the other jobs that read the same sites: the sitemap, dashboard-scan, document-watch and live-check jobs. No
other job is in it: `keep-live`, the dashboard fill, the refresh, the drift check, discovery and the DOI and CROI
crawls run on their own, and `keep-live` and the dashboard fill can read one dashboard host at once. The weekly
refresh reads no host the private fill reads (a test holds that), and the drift check skips the fill's sources.

A group keeps one job waiting, and GitHub drops the older waiting one when another arrives. A dropped job ends as
cancelled: the fill after a deploy and the three weekly jobs open their issue for it as for a failure, the live
checks' issue counts it as one, and the weekly crawl report lists a dropped job of a `whole_only` workflow.

**A refusal stops everyone.** The jobs share one private ops dataset, `host-state`: the time of the last request to
each host and its refusals. Each refusal is a file of its own and is never changed,
so an older copy can't undo a newer one. A 401, 403 or block page ends the run's reads of that host with no retry,
and for `fetching.refused_wait_hours` no ingest job asks it anything. A 429 (too many requests) is waited out once,
as the reply asks; if it comes again, the host is left for the rest of the run and until the next day (UTC). This
holds for every host a source reads. The sitemap, dashboard-scan, document-watch and live-check jobs read the same
record before they start (`health-data-registry host-state`): a live check of a stopped host is listed as not run,
neither passed nor failed. The stored copies stay as they are. The other jobs that only read (the drift check, the
refresh, discovery, the hosted server) don't read the record. A refused fill carries the `Publisher refused`
annotation, so the hourly retry leaves it alone.

**List first, then only what isn't held** (the source's `fetching` block in the catalog). The listing page is read
once a run and every file link it holds is saved with its link text and the date first listed. A saved file whose
address names its edition (`version_params`) isn't asked for again; one without is asked for conditionally, at most
once in `recheck_days`. A run reads every file it needs, at least `file_gap_s` apart and never under 10 s (the
maintainer's decision of 30 Dec 2026: no limit on files per day). Each file is saved on the runner as it arrives and
reaches private storage every 50 responses or 10 minutes (`control_plane/ingestion.yaml`), or when the run ends. So a
run that stops is carried on by the next, and a lost runner asks again only for what came after the last save. A
refusal stops the run at once. The schedule runs on the 17th and the six days after it, to carry on after a run that
stopped or failed: a source read whole asks nothing on those days, and a host left
alone isn't a new failure there. The weekly crawl report judges the fill on its last whole read since the 17th,
where `control_plane/crawl_slo.yaml` names that window (`due`) and counts whole reads only (`whole_only`): a run that
read part of a source, or nothing, is no pull. One that read nothing also never replaces the reason an earlier
failed or part-read run gave.

A source whose dated reads are of linked report files (`linked` with `history`) is filled here too, not by the
dashboard job: its files are asked for in the same way, and a read is stored only once every file is held. A question
never fetches them.

**What waits for a release.** The fill runs the served release's code and catalog, so a change to how it reads starts
with the first release that has it. The workflows' shared group, the drift check's skip and the other jobs reading
the record run main's code, so they apply at once.

### Sitemap snapshots (`sitemaps.yml`)

`health-data-registry sitemaps snapshot` takes a copy of each seed sitemap (listed in the private settings,
[below](#private-settings)), follows a sitemap index to
its children on the same host, and uploads in one commit, per seed, the gzipped sitemap, `latest.json` (every
page and its lastmod, with sha256 and `retrieved_at`) and the diff against last week (new, changed and removed
pages). The crawlers read that diff as their queue.

- **Where:** the private dataset `<owner>/health-data-registry-ops-sitemaps` (`naming.py`). The command creates
  it private on its first run if it is missing, and refuses to write if an existing one is public. Sitemap files
  are never written to git.
- **How:** headless Chromium (`browser_fetch.py`, Playwright) with the repo's honest user agent
  (`health-data-registry/<version> (+repo URL)`). Some government sites' edge network refuses plain HTTPS from
  cloud IPs and serves the same public sitemap to a browser. The maintainer allowed the browser fetcher on
  government hosts under stop conditions: [ADR 0013](../adr/0013-browser-fetcher-on-government-hosts.md).
  robots.txt is read first, by the same browser, and its Disallow and Crawl-delay rules are obeyed; requests to
  one host are at least 10 s apart. `--fetcher http` uses the guarded plain fetcher instead. The job runs in
  Playwright's container image for the Playwright version `uv.lock` pins, pinned by digest, so Chromium comes with
  the image and nothing is downloaded outside the lockfile (`tests/test_playwright_image.py` keeps the two equal).
- **Hosts:** only government hosts (`registry.is_government_host`), whatever the settings name. Child sitemaps
  must be HTTPS on the seed's own host; a gzipped sitemap is never expanded past 50 MB (the sitemaps protocol's limit).
- **Limits, fixed in code:** at most 10 seeds; no request is made after 90 minutes (`sitemaps.RUN_MINUTES`, inside
  the job's 120), and what was taken is uploaded.
- **Public output:** the log, step summary, artifact and issue name a seed only by its position in the settings,
  with a plain reason. Names, addresses and the refusals' own text are in the private dataset, in `runs/<time>.json`
  beside the sitemaps.
- **Refused:** a 401, 403 or 429, an edge challenge or access-denied page, a CAPTCHA, or a robots.txt that
  disallows the path or that the host refuses to show (only a 404 or 410 for robots.txt means "no rules") is
  final. The seed is not taken, the others are still uploaded, the job fails, and **report-blocked** opens the
  issue "Sitemap refresh blocked" (or comments on the open one) with the reasons. Settings or a token that can't be
  used open "Sitemap settings can't be used" instead: no publisher was asked. The job never retries another
  way. A maintainer can download the sitemap in their own browser and run
  `health-data-registry sitemaps snapshot --seed NAME --from-file NAME=PATH` instead.
- **Same-day re-runs:** each day's diff is against the last run on an earlier day, so a second run the same day
  (for example with `--from-file`) never empties that day's diff.

Until `browser_fetch.py` is on main, the job uses `--fetcher http` with a notice.

### Dashboard scan (`dashboard-scan.yml`)

`health-data-registry dashboard-scan --settings DIR --sitemaps DIR --out DIR
[--previous DIR]` reads this week's sitemap copies, keeps the health pages the settings file names, opens each in
the browser fetcher (honest user agent; the page as its scripts left it) and records Tableau, Power BI and ArcGIS
addresses. Each Tableau workbook on a host the settings name is also opened, and its tabs are read from the data
its server sends; the least recently listed go first, so a tab added later is found. The publisher's name is
written only where the settings give it. A dashboard the catalog already holds is marked; the rest appear in
`find_unloaded_data`, one row per workbook. Finding a dashboard never loads it.

Its settings are the [private](#private-settings) `dashboard_scan.yaml`. The workflow's one step with a token for
them fetches the file into a folder (`private_settings.py`); the run records its sha256 and the dataset commit.

- **Limits fixed in code:** HTTPS only, government hosts only, at least 10 seconds between page loads, at most
  500 page loads and 90 minutes a run. Settings can only tighten them.
- **robots.txt:** obeyed. The exception is a host a catalog entry records as a reviewed government host
  (`government_host: true`), where a disallow is not followed and the address is recorded
  ([ADR 0016](../adr/0016-crawler-factory.md)'s government-host policy). A Crawl-delay is kept.
- **Refused:** a challenge page or a 401, 403 or 429 stops that host for the run.
- **Order:** pages never tried, then changed pages, then failed ones (the longest-waiting first).
- **Where:** the private ops dataset `<owner>/health-data-registry-ops-source-index`, as `dashboards/latest/`
  (`dashboards.csv`, `failures.json`, `settings.json`, `robots_overridden.json`) and
  `dashboards/checkpoint.json`, written after every page. The Michigan source index (`latest/sources.csv`) and
  the discovery run are never touched.
- **When it fails:** a refusal, no page matching the settings, or nothing loading ends the run with an error and
  opens the issue "Dashboard scan needs attention". What was recorded is uploaded all the same. The log is
  public, so it never quotes a settings value.

### Link finder

Part of `dashboard-scan.yml`, and on only when the private settings dataset holds `link_finder.yaml`
([ADR 0025](../adr/0025-dataset-discovery.md), note of 26 Dec 2026). Without it the run is the dashboard scan alone.

1. **Every link** (`link_finder.py`, `site_crawl.py`, `crawl_jobs.py`). Every link on every page opened is
   kept, `mailto:`, `tel:` and `http:` ones too: from `href`, `src`, data attributes and addresses written into
   the page's scripts, as the page reads after its scripts ran. Session, tracking and key parameters are removed.
   The `scan` job records the links of the listed health pages, seeds each site and queues what is due. The crawl
   jobs then go through every page of each site until none is left.
   - **Jobs:** each site has a `group` in the settings, so it is in exactly one job and its host has one reader in
     the crawl. The `shared_group` holds the hosts other scheduled jobs also read (`www.michigan.gov`): it crawls
     in `publisher-reads`, in two turns of at most 60 minutes, so a waiting fill goes in between and never waits
     longer than for the scan itself. Each other group (at most 6) is a job of its own, side by side, for at most
     90 minutes. Each job crawls in three parts and saves after each, so a job that dies loses at most its last third;
     a part no merge took in, its dashboards included, is taken in by the next scan.
   - **One reader:** a host, with or without `www.`, is in one group only, and a site on a catalogued source's host
     must be in the shared group. A host resting after a refusal is skipped, and its pages keep their place.
     `max_pages_per_run` is each crawl job's limit over its thirds and turns. A job takes its sites in turn in proportion to their caps, so their 10-second waits overlap.
     Pages any job opened that day count against a site's cap, so a cap is a day's cap.
   - **Merge:** each job uploads its own part; the `merge` job takes in the parts that arrived. A failed job costs
     only its own sites' progress, which the next run makes up.
   - **Order:** never-opened before opened before; health and data pages and pages the screen scored high first,
     news and press releases last.
   - **Endless pages:** addresses that differ only in numbers or query values share a pattern, capped
     (`query_cap`, `number_cap`); those past it are set aside and counted by pattern. A path more than 12 folders
     deep is set aside too.
   - **What is opened:** only what a person can click (a page's links, not what it loads or names in a script),
     read against its `<base href>`. Never plugin folders, `xmlrpc.php`, `wp-json`, feeds or image stores; nothing
     under `/_api/` is opened or kept, nor is a page's redirect into any of these followed. An address that turns out to be a file is listed as one. `www.` and the bare
     host are one page at one pace. Mail and phone links are counted, not kept.
   - **Where a page ended up:** links are read against the address after any redirect, and the page is filed there.
   - **Order** follows the settings' words: `first_words` (publications, reports) ahead, then `health_words`, then
     the rest, `last_words` last. What is queued is re-ordered when the words change.
   - **A day's cap** is counted per site on its own, so no tidy, requeue or restart lowers it.
   - **A server error or timeout** is asked again twice in the same run, 5 and 10 minutes later, then in the next run.
   - **Redirects** are judged before they are followed: the page's own redirect off its hosts refuses the page; an
     image's or script's is dropped and the page kept; `http` on an allowed host is asked for by `https`. A start page
     that led to another host, or outside a vendor folder, is asked again once that site's settings change.
   - **Vendor folders:** some governments' sites keep their files, `robots.txt` included, on their website vendor's
     host. A site's `vendor_folder` (`host/folder/`) opens that folder for that site only, in its job: nothing else on
     the vendor's host but its `robots.txt`, which is obeyed. The site and the vendor's host share one 10-second pace,
     and the trial pull has the same allowance. A vendor's host is never a government host. The folder's host must be under one of the settings' `vendor_domains`,
     never an IP address or a single word, and the folder is below the host's root. A refusal from the vendor rests
     the vendor's host, and with it the sites that keep files there.
   - **Changes:** a page a sitemap redates is opened again; any other after `recheck_days`.
   - **Refused:** a refusal from any phase goes to the jobs' shared record of refusals, so nothing asks that host
     again for 7 days, a 429 included; a crawled site shows it in its coverage and the others go on.
   - **robots.txt:** obeyed on every host the crawl and the trial ask. A reviewed source's `government_host`
     override is for reading its known data, and applies only to the listed health pages and Tableau tabs, as before.
     A page it closes stays in the inventory, marked "closed by robots.txt" and counted in its site's coverage.
   - **New sites** (`join`): a government host a health page links to, that the screen rates a Michigan public
     health site, joins on its own, a few a run and no more than `max_joined` in all. Hosts ending as `never` lists
     don't join, and one added there after joining is left. Other hosts go to a list for a person. A data file on a
     host the job doesn't open, such as a file vendor no site names, is marked for a person in `scored.csv`.
   - **Schedule:** Mondays, and daily while there are pages never opened. A small `due` job decides that without
     taking a place in `publisher-reads`. On those other days the scan opens only health pages never opened and no
     Tableau tab, and the crawl jobs only pages never opened. An address that can't be read is counted as
     "unreadable" in the coverage and costs nothing else.
   - **A trial by hand:** `link-crawl --settings DIR --previous OUT --out OUT --hosts STOPS --group 0` crawls with
     no token and no upload, from the sites' start pages. `--pages KEPT` keeps each page's text there and reads a
     kept page instead of asking again; `--replay` asks for nothing and leaves a page not kept for a later run, so a
     change to link reading is tried on a fresh `OUT` first. A scheduled job refuses both.
2. **Score** (the `score` job, in the `discovery` environment). Rules first: already in the catalog, a social
   host, the page itself or an image, or navigation (on more than a set share of the pages read). The rest go to
   the automated screen ADR 0025 names, several links a request, with their text, heading, page title and address
   only. An answer is asked again only when the model or the questions change. The score is a suggestion for a
   reviewer (hard rule 9). An account out of credit (status 402) stops the screen at the first such answer and fails
   the job; every link not scored waits for the next run. The merged inventory is already saved by then, so the
   crawl goes on from it whatever the score job does.
3. **Trial pull** (`link_trial.py`, the `trial` job, in `publisher-reads`). The best new links at or above the
   cut-off, up to the cap, are each fetched once ever, with the scan's browser fetcher, robots.txt policy and pace,
   on government hosts and the sites' vendor folders only, and up to the size cap. A refusal stops the host and is recorded for every job that
   reads it. The file is read by what its bytes are (CSV, TSV, xlsx, ruled PDF tables, HTML tables, JSON records)
   and profiled: columns, rows, blanks, periods, places and marks. The row guard reads each table under its header and
   under each leading row taken as one, so a title can't hide it. A file is called population-level only when all
   of it was read: more than 10 tables, a hidden sheet or any PDF (only ruled tables are read) is "not checked",
   flagged when a table shows a person and never drafted. Links written inside any pulled file stay in the
   private inventory, cleaned like any other, and are never sent to the screen. Each link's turn is saved before it
   is fetched, so a job that dies never pulls a file twice. A file it
   reads as one row per person, or whose wording uses a person-level term, is flagged and not drafted; one with no
   readable table is not checked, so not drafted either. Dashboards are recorded as found and not tried.
4. **Drafts** (`link_drafts.py`). A draft catalog entry, contract and semantic model, loaded through the
   registry's own loader before it is kept, status draft and private, with open questions for what only the
   publisher can say. No model writes any of it. [/add-source](../../.claude/skills/add-source/SKILL.md) starts
   from it.

- **Where:** the private ops dataset `<owner>/health-data-registry-ops-source-index`, under `links/`:
  `latest/inventory.sqlite` (every link, the pages it is on, the queue, the joined sites, the patterns set aside),
  `latest/coverage.json` (per site: pages known, opened, left, failed, set aside, refused, and links by kind),
  `latest/scored.csv` (each link once, with the rule that set it aside or its score), `latest/trials.csv`,
  `latest/file_links.csv` (links inside pulled files), `parts/` (the crawl jobs' parts, until merged), `files/`, `trials/` (one report a file) and `drafts/`. The
  log gives counts only. The `merge` job's line "sites not opened" counts, by reason, the sites no page of which
  could be opened. A site is done when its coverage shows nothing left.
- **Settings** (`link_finder.yaml`, [private](#private-settings)): `version` (1), `nav_page_share`,
  `nav_min_pages`, `skip_link_hosts`; `sites` (each `host`, `aliases`, `start`, `sitemap` (a name in
  `dashboard_scan.yaml`), `health` path prefixes, `cap`, and optionally `vendor_folder`), `max_pages_per_run`, `recheck_days`, `query_cap`,
  `number_cap`, `health_words`, `last_words`, `first_words` (optional), `shared_group` (each site and `join` also name a `group`); `join` (`score`, `max_new_per_run`, `max_joined`, `cap`, `suffixes`, `never`);
  `screen` (`url`, `model`, `links_per_request`, `max_per_run`, `max_retries`,
  `max_wait_seconds`, `max_run_minutes`, `questions`, with `holds_data` yes-or-no and, for `join`,
  `michigan_health`); `trial` (`cutoff`,
  `max_per_run`, `max_bytes`); and optionally `vendor_domains` (needed for any `vendor_folder`) and `known_links`,
  report addresses found by hand.
- **Reports found by hand:** with `known_links`, each `link-score` run prints how many the recorded links hold and
  how many score at or above the trial cutoff, and keeps one row per address in `latest/known.csv`.
- **How good the score is:** run by hand, with the screen's key as `GEMINI_API_KEY`:
  `health-data-registry link-check --settings DIR [--previous DIR]` scores links whose answer is known
  (catalogued sources' own, and `eval/plain_links.yaml`) and prints, for each score band, how many lead to data.
  `--previous` (a copy of the source index) uses the text those links really had.

### Dataset discovery (`discovery.yml`)

`health-data-registry discover` ([ADR 0025](../adr/0025-dataset-discovery.md), `discovery.py`) lists each portal
in the private settings' `discovery.yaml` ([below](#private-settings)) through its own catalog API, marks the datasets the catalog already holds, and
sends each new or changed one to the automated screen. Its answers are a suggestion for a reviewer (hard rule 9);
nothing is loaded.

- **Where:** the private ops dataset `<owner>/health-data-registry-ops-source-index`, as `discovery/<date>/` and
  `discovery/latest/` (`candidates.json`, `scored.csv`, `questions.json`, `run.json`). The next run reads its
  earlier answers from `latest/`, and the upload removes any file of `latest/` the run didn't write. The Michigan
  source index in the same dataset (`latest/sources.csv`) is never touched.
- **Secrets:** `DISCOVERY_SCREEN_KEY` and `DISCOVERY_HF_TOKEN`, in the `discovery` environment only (below).
- **Limits:** the run stops listing and screening at the config's `screen.max_run_minutes`, never above
  `discovery.MAX_RUN_MINUTES` (130), and never waits past it; the job's 150-minute timeout is at least 20 minutes
  longer, so a slow week is kept, not killed. A download error from the Hub stops the job
  before anything is screened; only an empty `latest/` means "no earlier run". At most 10 portals, each named once,
  one 10-second pace per host for the run, and no catalog page is asked for after the run's minutes: the listing is
  reported cut short and its unread rows are kept from the last run. The public log and issue name a portal only by
  its position; `run.json` in the private dataset has the names. Settings that can't be used get their own issue
  text.
- **Busy listings:** a catalog page that answers 429 or 503 is asked for again only when the config's `catalog_api`
  names both `max_retries` and `max_wait_seconds` (the config is refused if it names only one). It waits as the
  page's Retry-After asks, or 5 s doubling to at most 60 s when the page gives none, at most `max_retries` times per
  page. A wait longer than `max_wait_seconds`, or one that would end after `screen.max_run_minutes`, fails that
  portal's listing instead, as a busy page does today, so it fails the run and opens the issue below. The listings'
  waits come out of the same `screen.max_run_minutes` as the screen; `run.json`'s `listing_wait_seconds` and a log
  line say how long they took. With neither key, a busy page fails the listing at once.
- **Failures:** a portal whose listing fails keeps its rows from the last run, and the others go on. A run with no
  key, a screen that stopped early (an account out of credit stops it at the first such answer) or a listing cut
  short shows a warning and a summary line. A refused key or a
  failed listing fails the run after its upload, and **report-failed** opens the issue "Dataset discovery needs
  attention" (or comments on the open one).

### Can every source be read? (`crawl-report.yml`)

After a refresh publishes a release, and again before the weekly report, `scripts/read_check.py` opens that release
and, for each public source, asks `Hub.why_unreadable` and reads a few rows through the normal read path. It does so
twice: with the code on main, and with the release tag last deployed to the Space, and the report says which of the
two each problem affects and what fixes it. Private stores are counted, never named. It only reports: the release
goes out whatever it finds. To run it by hand: `gh workflow run crawl-report.yml -f job=check` (`-f release=<tag>`
for an earlier release).

### Publishers' notes (`refresh.yml`)

Each refresh also saves the publisher's own notes about every source it covers (`source_notes.py`): the catalog
entry's `codebook_url`, each contract's `businessDefinition` addresses and an AtlasPlus source's codebook and notes.
There is no second list. An address several sources share is read once. Copies are private, in the raw archive under
`notes/`: `notes/raw/<sha256>` for each new edition, and one `notes/log/<run>.ndjson` a run with each address, its
fetch time and sha256. A page that can't be read is recorded and the last good copy stays; nothing waits for this
job. The weekly crawl report says how many were read, which sources have a page that wasn't, and which sources'
notes changed, so someone re-reads the wording their contracts quote. A contract is never changed from here. A
failed job or upload opens the refresh-failure issue and is said in the report.

AtlasPlus differs: its refresh reads the codebook and notes as part of the data (the codes can't be read without
the codebook), so there a failed notes page fails that source's pull, and the release keeps its last good one.

### Weekly document check (`document-watch.yml`)

Re-reads the publisher documents saved in the private source-index dataset, and the pages that linked to them for
new ones on the same host (`document_watch.py`). A file is stored only when its sha256 is new, under
`documents/raw/`; each run adds `documents/log/<run>.ndjson` and `documents/changes/<run>.json` (new edition, new
document, document gone, and the catalogued sources to pull again). Nothing earlier is replaced or removed, and the
log is the saved progress: a run takes what has waited longest, and among equals what a catalogued source or a dated
series depends on first. Finding a file never loads it: that still takes a catalog entry and a contract.

Fixed in code: documents only (no ArcGIS, data-service or workbook address, never who.int), catalogued and
government hosts, and the publisher hosts the maintainer lists in `publisher_hosts` (the maintainer's list, empty
unless the maintainer adds one), at least 10 s between requests to a host, and the most a run may ask or take. A
catalogued host's `government_host` and `min_interval_s` apply. robots.txt is overridden on government hosts (the
maintainer's decision), and each override is written to the run's private log. A publisher's refusal is final for that
address; a robots.txt skip is not a refusal and is tried again later.

Nothing marked person-level is requested: every request and redirect hop is checked first. A found list without its
`person-level (yes / no)` column, a value other than yes or no, or a mistyped `skip_hosts` entry stops the run. The
browser reaches only its page's own host, and is never used on a host that holds a person-level address. A redirect
within one host that the browser follows itself is checked after the load, and what it returned is dropped. The log
and the run summary give counts and catalogued source ids only.

### Private settings

By the maintainer's decision of 23 Dec 2026, the discovery settings (`discovery.yaml`), the sitemap list and the
dashboard scan's settings (both in `dashboard_scan.yaml`) and the link finder's (`link_finder.yaml`) are not in this repository. They are under `control_plane/` of the private dataset `<owner>/health-data-registry-ops-source-index`,
and `private_settings.py` reads them: from the folder `HDR_SETTINGS_DIR` (or a command's `--settings`) when set,
else from the dataset, which must be private. A job that can't have them stops and says why; each run's output
records the file's sha256 and the dataset commit.

Anyone holding a token with write access to that dataset can change these files, with no pull request, and so
change what the jobs list and take. What the settings can't change is fixed in code: government hosts only, the
catalog API's path, the pace and the caps, the floor of the person-level cut-off, its base terms and its question.

The hosted server keeps the last good copy when a later read fails, asks again after a minute, and logs why (no
token, no value from the files). A maintainer running `sitemaps snapshot --from-file` with no `HF_TOKEN` set uses
their stored Hugging Face login.

The document check's `document_watch.yaml` is there too, with exactly these keys: `version` (1),
`max_requests_per_run`, `max_run_minutes`, `recheck_days`, `refusals_to_skip_host`, `document_types`, `skip_hosts`
and `publisher_hosts`.

Each token needs read access to that dataset:
`DISCOVERY_HF_TOKEN`, `HF_CRAWL_TOKEN` or `HF_TOKEN` (`sitemaps.yml`, `dashboard-scan.yml`), and the Space's `HDR_PRIVATE_HF_TOKEN`
(the list of data not yet loaded).

### Deploy the Space (`deploy-space.yml`)

Deploys only from a release tag (`vX.Y.Z`), never on a push to a branch and never from a pull request. The
deploy job runs in the GitHub environment `space`, whose deployment rule allows only `v*.*.*` tags. The
**verify** job (`verify-main-ci.yml`, shared with the release and the hub publish) checks, through the GitHub API, that the tagged commit is on main and that CI passed on main for
that commit; only then does the **deploy** job, which alone gets the token, upload `space/` to the Space as one
commit. To redeploy a tag, run the workflow by hand with "Use workflow from" set to that tag; any other ref is
refused. Files in the Space that aren't in `space/` are deleted, so `space/README.md` must hold the Space's
config header. Before uploading, the deploy job writes the tag and its commit into `space/Dockerfile`'s empty
`HDR_TAG` and `HDR_COMMIT`, and the Space's build checks the tag still names that commit; a release without
`space/` skips with a notice.

### Drift check and keep-alive (`drift-check.yml`)

`check-contracts` asks each publisher whether it still serves every field its contract reads, for every
catalogued source, the live-only ones included. The Tableau sources (Detroit Health Department, MDHHS measles)
answer only a real browser, so this job installs the `browser` extra and runs in Playwright's container image,
pinned by digest, as `sitemaps.yml` does; the refresh's publish job checks only the `hosting: public` sources it
fetched and installs no browser. A source read as a listing of item pages (the CROI abstracts) is skipped with
its reason printed: its own crawl stops on a reply that isn't the publisher's item page, and names a field it can't
read in `parse_problems`. A run that reads no publisher (every selected source skipped) fails rather than pass. On failure on main, the job opens the issue "Contract drift: a publisher changed", or comments on the open
one; when the failure came before any publisher was asked (pulling the image or installing the dependencies), it
uses the issue "Drift check could not run" instead. Only that job has `issues: write`.

The keep-alive job re-enables each scheduled workflow through the API every week (`actions: write`, that job
only). GitHub disables scheduled workflows in a public repository after 60 days with no repository activity.
A workflow the maintainer disabled by hand is left alone. If the drift-check workflow itself has been disabled,
re-enable it once in the Actions tab.

### Go-live eval (`golive-eval.yml`)

Hard rule 17's question tests (eval/README.md, "Go-live runs"). They are optional, block nothing and gate nothing
(the maintainer's decision of 25 Dec 2026).

**Who starts it, and how.** Only the maintainer, by hand: Actions > Go-live eval > Run workflow, from `main`, with
`datasets`, the ids to test, separated by commas or spaces. There is no schedule, and no push or pull request starts
it. The workflow is disabled in the repository's Actions settings, and that is the only thing that keeps others from
starting it: a person and an agent act through the same GitHub account, and a run spends money. Only the maintainer
enables it, for the run they want, and disables it again after.

The plan job refuses any other ref, and an empty or malformed list, before any secret is read. Of the named
datasets, it plans those that are unready, `hosting: public`, have complete dbt models and are not cooling down, up
to `ci.max_datasets_per_run`. The run's summary says why each other one is left out, and the run fails when none can
run. Then, per dataset, in the environment `eval` (main only): a fresh lake copy, its context pack, three writer
calls, three sets registered by their sha256, the answerer (`eval/drive.py`), the judge, and the readiness records.
A dataset's job fails when any of its sets failed, after trying them all. When the plan and the environment check
passed and the run was not cancelled, an export job appends the runs to the ops log once `validate` passes on the
export, writes the job summary and files the fix items as issues; then a pull-request job opens a bot pull request
that changes `control_plane/readiness_runs/` and nothing else.

Runs share one concurrency group, so one writes the ops log at a time. GitHub keeps one pending run in a group: a
third run replaces the one waiting, which then has to be started again.

The writer, answerer and judge models, the caps and the focuses are in `control_plane/golive.yaml` (`ci`), which
changes only in a pull request of its own; a run counts toward going live only when its models are the ones named
there. Without a `ci` block the plan fails and nothing runs. Before any dataset job starts, a `models` job looks
up each of the three model ids with the eval key and fails, naming the id, if the API doesn't know it (#721).

The dataset jobs run `ci.max_parallel` at a time, each with its own lake, so they can't share a host's pace; each
sets `HDR_PACE_SCALE` to the number of jobs running together (`ci.max_parallel`, or fewer when fewer datasets are planned) and waits that many times the usual pace (`access.pace_scale`, #832). A
job that hits its time limit still uploads the records and registrations of the sets it finished (#831).

**Age sealing is optional.** A set's plaintext (questions and answer key) and the judge's fix items (written after
it read the key, so they can quote a question) exist only in the run job's temporary directory, which the job
deletes. With the `eval` variable `EVAL_AGE_RECIPIENT` set to the maintainer's age public key, each set and its full
fix items are also encrypted to that key and stored in the private ops dataset (`golive/<dataset>/<set
sha256>.age` and `golive/<dataset>/fix_items/<set sha256>.json.age`). That copy is for the maintainer alone: to
audit a judge's verdict, check a disputed answer key, or read a fix item's words. Without the variable nothing of a
set outlives the job but its sha256 (`control_plane/readiness_runs/sets.jsonl`, with `ciphertext_sha256` null) and
its scored record, and the fix items survive only as their redacted form. Either way no agent, and nothing in git or
on Hugging Face, holds a question in plaintext (hard rule 14). When `control_plane/golive.yaml` names a
`seal_recipient`, the variable must hold that same key: with any other, each dataset's job fails before anything is spent. The job summary, the artifact and the issues carry
only where, a file the repository holds, and a key; issues are de-duplicated by that key against every earlier fix
issue, open or closed, and capped at `ci.max_issues_per_run` a run.

**The bot's pull request** is opened with `GITHUB_TOKEN`, by a job with no environment and no secret whose token
alone has `contents`, `pull-requests` and `actions` write. Before it pushes, it refuses an export that changes
anything outside `control_plane/readiness_runs/`, and runs `contract_check` against main (the isolation and
append-only checks). A pull request opened with `GITHUB_TOKEN` starts no `pull_request` or `pull_request_target`
workflow, so the job then starts `ci.yml` on the bot's branch by `workflow_dispatch`. Any dispatch on a branch other
than main reads main's merge base, so the contract-version and isolation checks run as on a pull request,
and everything else runs too; the branch is tested as it stands, not merged with main (whoever merges runs the local
check of the merged tree, [PR gate, step 4](README.md#the-pr-gate)). Its "CI result" check run is on the branch's head commit, which is the
pull request's head; main's ruleset requires "CI result" from GitHub Actions (not strict), so that run satisfies it.
The export comes from the whole ops log, so each new bot pull request holds every earlier one's runs: the job closes
the earlier open ones, with a comment naming the new one. The Trusted gate does not start by itself on this pull
request; editing its title starts it, and the body says so
([#1017](https://github.com/jtouley/health-data-registry/issues/1017)). Nothing turns on auto-merge: the maintainer
approves the export before the orchestrator merges the pull request. The bot's commit carries no agent trailers and runs no pre-commit hooks: it
changes only the export, which the dispatched CI checks.

The environment `eval` needs two secrets: `ANTHROPIC_API_KEY` and `EVAL_HF_TOKEN` (write access to the ops eval
dataset). The run fails closed at its first step, naming each one missing. `EVAL_AGE_RECIPIENT` (a variable, not a
secret) is optional; set but not an age public key (`age1...`), it fails the run too. Each dataset's job summary says
which sealing it used.

One repository setting: **Settings > Actions > General > Workflow permissions > "Allow GitHub Actions to create and
approve pull requests"** must be on, or GitHub refuses the pull request; the job then deletes the branch it pushed and
fails with that step named, and the next run tries again. GitHub offers no create-only form of the setting: it also
lets any workflow's `GITHUB_TOKEN` with `pull-requests: write` approve a pull request as `github-actions[bot]`. Main's
ruleset requires no approval today; if it ever does, an approval by `github-actions[bot]` must not count toward it
because the workflow cannot independently review its own work.

### Nightly live checks (`live-checks.yml`)

Every `network` test under `tests/` (what `make test-network` runs: the checks in `tests/integration` and the
fetcher's own live test) asks each publisher for a small slice
and check it against the contract: every field the contract reads is still served, required fields are filled,
codes are the catalogued ones, and a few published figures come out the same two ways. They run every night on
main, so a publisher-side change (a renamed field, a new code, a moved file) shows up the next day rather than at
the Friday drift check or the Tuesday refresh.

1. **live** (`contents: read`, 30-minute timeout, no secret and no environment: no live check needs a key) runs
   `scripts/live_checks_nightly.py run`. It runs the checks in a child pytest that records each failure's test id
   and pytest's one-line message, and keeps going past a module that can't be collected (that module counts as a
   failed check). **Each failed check is retried once, at most**; one that passes then is listed as "passed on
   retry" in the job summary and does not fail the run, so a dropped connection doesn't open an issue, while a
   check that fails twice does. The retry waits `retry_wait_s` seconds first, read from
   `control_plane/live_checks.yaml` (hard rule 16; it changes only in a pull request of its own), so a publisher's rate limit can reset; when that value is missing
   or not a positive number, the job runs no check and fails with a message saying so. A
   skipped check counts as passed; the summary says how many skipped. `HDR_LAKE` is a new, empty temporary
   directory: the job fails if the checks wrote anything there, or added, removed or rewrote any file in the
   checkout, ignored files such as `lake/`, Parquet and DuckDB included (each file's size and modification time,
   before and after), since live checks fetch at test time and write nothing (hard rule 5). Writes outside the
   lake and the checkout (`$TMPDIR`, `~/.cache`) are not checked. The report goes to the job summary and, as one
   line of JSON, to the job's output.
2. **report** (main only, `issues: write` on this job only; it installs nothing and runs only the script's
   standard-library half, on `ubuntu-24.04`'s own Python 3.12) finds the tracking issue among the open issues that
   `github-actions[bot]` opened by its label `live-checks-failing` and a hidden marker that only the script writes
   in the body, never by title or label alone. If the live job failed, or ended without a report (a timeout, a
   cancelled run, a broken install), it opens the issue "Live publisher checks failing", or replaces the open
   one's body with this run's failures and comments with the run link, and closes any second tracking issue as a
   duplicate. A run cancelled by hand counts as a failure too, since GitHub may report a timeout as a cancel. If
   the live job passed, it closes the issue with a comment linking the green run; if it passed but its report was
   lost, it leaves the issue alone. The issue lists test ids and pytest's one-line messages only, never a whole
   response body: each message is cut to one line of at most 200 characters and shown as code, though an
   assertion message can quote that much of a value the publisher sent. The live job keeps a message only for a
   check whose module names catalogued datasets that all allow redistribution, read from the catalog's licences;
   a check of a restricted source (WHO GHO, say; hard rule 10), one that names no catalogued dataset, or any
   check when the catalog can't be read, is listed by its test id with a line saying its details are not quoted in the report or public job log.

The workflow is in the weekly keep-alive list. To reproduce a failure locally, run `make test-network`; to run
the nightly job by hand, `gh workflow run live-checks.yml` (from another branch it runs the checks but leaves the
issue alone). Runs are one at a time per branch: a running job is never cancelled, but a newer queued run on the
same branch replaces an older pending one.

### Fuzzing (`cflite_pr.yml`, `cflite_batch.yml`)

ClusterFuzzLite builds `.clusterfuzzlite/Dockerfile` (OSS-Fuzz's Python builder, pinned by digest) and runs
`.clusterfuzzlite/build.sh`, which bundles each `fuzz/fuzz_*.py` harness with PyInstaller, plus its seed corpus
(`fuzz/corpus/<harness>/`, tiny hand-written inputs only), dictionary and libFuzzer options (10 s and 2 GB per
input). `.dockerignore` keeps `lake/`, `.env*`, `.venv/`, `dist/` and `.git/` out of the image, also for a local
build from a working copy. The image runs Python 3.11, so the build installs the hash-pinned
`fuzz/requirements.txt` and bundles `src/` directly; a harness may import only modules that run on 3.11.
`fuzz/requirements.txt` is generated from uv.lock (`make fuzz-requirements`: uv.lock's versions, PyPI's hashes
for 3.11), so the fuzzer runs the DuckDB and sqlglot that production runs. Dependabot bumps only uv.lock; a test
fails until `make fuzz-requirements` is run and its output committed.

| Harness | Code under test | Property |
|---|---|---|
| `fuzz_sql_guard` | `sql_guard.guard_sql` | Refuses with `SqlRefused`, or what it accepts is, by DuckDB's own parse of the generated SQL, one SELECT reading catalogued tables or its CTEs, calling only allowlisted functions, joining only declared pairs, with a LIMIT no larger than the cap |
| `fuzz_sitemap_parse` | `sitemaps.parse` | Pages or child sitemaps, or `SitemapError` |
| `fuzz_https_csv` | `adapters/https_csv.records`, in UTF-8 and Latin-1 | Text records, or `ValueError` |
| `fuzz_json_adapters` | `adapters/socrata` and `adapters/who_gho` pages and field lists | Flat records, no more than `max_rows` in all, or `ValueError` |

Any other exception, a timeout or running out of memory is a finding. File it as an issue with a minimal
reproducer. A harness may skip a filed finding behind a `KNOWN_*` flag that names its issue, so it keeps finding
new ones; set the flag to `False` with the fix. A skip matches only that issue's exact failure: the exception
type, the function that raised it, its message and the input shape the reproducer needs. Any other failure, even
of the same type, still fails the run, and `tests/test_fuzz_harnesses.py` checks that it does. Run a harness locally with Atheris installed (`pip install atheris`, on
Python 3.11 to match the image): `PYTHONPATH=src python fuzz/fuzz_sql_guard.py -max_total_time=60
fuzz/corpus/fuzz_sql_guard`. Point libFuzzer at an empty scratch directory first if you don't want it to add
inputs to the seed corpus.

**The inputs earlier runs saved.** The weekly run on main uploads each harness's grown corpus as the artifact
`cifuzz-corpus-<harness>`. Before either workflow fuzzes, `scripts/fuzz_corpus.py` asks for the two newest by
name and adds their inputs, without duplicates, to the harness's seeds: three API calls a harness. Two, because a
weekly run whose lookup failed uploads a set grown from the seeds alone, which must not replace the full one. ClusterFuzzLite's own lookup is turned off
(`github-token: none` on the fuzzing step, `keep-unaffected-fuzz-targets: true` on a pull request's build), because
it lists every artifact in the repository, once per harness and once for a coverage report no workflow here makes. On
25 Dec 2026 those listings used up the hourly API allowance that every workflow shares, so CodeQL's uploads and the
refresh's CI check failed. If a lookup fails, the harness fuzzes from the repository's seeds and the run shows a
warning naming it; ClusterFuzzLite's own "Failed to download corpus" line is expected in every run.

Harnesses still to write when their code reaches main: the PDF table parser (`pdf_tables`, the Wayne County
adapter, #27), the Tableau bootstrapSession parser (#19), and the HTML and DOCX parsers.

## Where a stopped read carries on

`checkpoint.py` saves each response before the next is asked for (a listing crawl keeps its own walk and uses it
only to stop and flush).

| Kind of read | Carries on | From | Never asks twice for |
|---|---|---|---|
| Private crawls (`ingest`: listings, fills, conference harvests) | in the next run | the saved responses in the source's private dataset | a saved response |
| PubMed (`ingest --years all`) | in the next run | the saved responses, and the years stored since the crawl began | a saved batch, or a year this crawl stored |
| Socrata refresh of one source, with retry waits and no row cap | in a new try of the same job | the pages already read; the check after the last page reads the table again if it changed since the first try (and notes a load it can't check) | a saved page, while the table is unchanged |
| Any other refresh (a run over many sources, a capped one, OData and the rest), and sources read live | no: the source starts over | | |

A job that dies completely starts a refresh over: its pages are in a temporary folder that goes with the job, and
nothing is stored between jobs for it. A server's read for a question never resumes.

## Free-tier limits (checked against GitHub's docs, 24 Nov 2026)

| Limit | Value | How the workflows fit |
|---|---|---|
| Job time, GitHub-hosted runner | 6 h per job | CROI slices stop at 140 requests (~4.7 h), step timeout 330 min, job timeout 360 min; DOI jobs 45 min (350 min for `year=all`), the sitemap job 120 min (it stops asking at 90) |
| Workflow run time | 35 days per run (the older 72 h limit no longer applies) | No run is near it |
| Concurrent jobs, free plan | 20 (5 macOS) | The refresh matrix is 5 jobs; the DOI matrix 4 |
| Matrix size | 256 jobs per run | 5 |
| Cache | 10 GB per repo; entries not accessed in 7 days are evicted; oldest first when full; branch-scoped | Not used for correctness: every run fetches fresh and crawl state is on Hugging Face |
| Artifacts and logs | Kept 90 days by default; 1 to 90 days in a public repo | No lake goes into an artifact (the hand-off bucket); publish checklist and dbt's run record 30 days |
| Schedule | Delayed under high load, especially at the top of the hour; runs only on the default branch; shortest interval 5 min | Every cron is off the hour; nothing relies on exact timing |
| Inactive repos | Scheduled workflows are disabled after 60 days with no repository activity (public repos) | Weekly keep-alive job |
| Concurrency groups | One run running and one pending per group; a newer pending run cancels the older pending one | `cancel-in-progress: false` in every scheduled workflow, so a running crawl, refresh or batch fuzzing run is never cancelled; a skipped pending slice is picked up by the next schedule. `cflite_pr.yml` sets `cancel-in-progress: true`, so a newer push cancels the PR fuzzing run it supersedes |
| `GITHUB_TOKEN` API rate | 1,000 requests per hour per repo | The issue, verify and keep-alive jobs make a handful |

Sources: GitHub Docs, "Actions limits", "Events that trigger workflows" (schedule), "Dependency caching",
"Concurrency", "Managing GitHub Actions settings for a repository" (retention).

## Secrets and variables

### GitHub environments (maintainer, once)

A repository secret can be read by any workflow run on any branch by someone with write access, so the two
jobs that write public things, and the crawl key check, read their secrets from a GitHub **environment** whose
deployment rule GitHub enforces, even if a workflow file is edited. The crawl, sitemap and dashboard jobs that
hold a Hugging Face token are moving into one too (`crawl`; the dashboard scan first). Under
Settings → Environments, the maintainer creates:

| Environment | Used by | Deployment branches and tags | Secrets to move into it |
|---|---|---|---|
| `space` | `deploy-space.yml` deploy | Selected tags only: `v*.*.*` | `HF_TOKEN` (or `HF_SPACE_TOKEN`) |
| `hub-publish` | `refresh.yml` publish | Selected branches only: `main` | `HF_TOKEN` (or `HF_CRAWL_TOKEN`) for the hand-off bucket and the release gate's dataset, which the publish job reads and writes; `HF_PUBLISH_TOKEN`, if set, is used for the upload to the public dataset only |
| `discovery` | `discovery.yml` discover; `dashboard-scan.yml` score | Selected branches only: `main` | Environment secrets only, with names used nowhere else, so no repository or organization secret stands in for them: `DISCOVERY_SCREEN_KEY` (the screen's key) and `DISCOVERY_HF_TOKEN` (write access to `<owner>/health-data-registry-ops-source-index`, ideally fine-grained to it alone). Without the token the run stops at its first step |
| `crawl` | `check-crawl-keys.yml` check and hugging-face; `dashboard-scan.yml` every job but score; `golden.yml` golden; `crawl-openalex.yml` lookup | Selected branches only: `main` (required: a workflow's own main-only check is only an early refusal). **No required reviewer and no wait timer**: either would hold every scheduled crawl | `CENSUS_API_KEY`, `SOCRATA_APP_TOKEN`, `OPENALEX_API_KEY`, `HF_TOKEN` (or `HF_CRAWL_TOKEN`) |
| `eval` | `sealed-test.yml` evaluate and label-check; `routing.yml` sealed (the routing check's held-out set, after merge and nightly only); `golive-eval.yml` models, run and export | Selected branches only: `main` (required: both workflows refuse to read a sealed set without it). **No required reviewer** (the maintainer's decision of 9 Dec 2026): the protection is the key living only in `eval`, reachable only from main, and `sealed-test.yml` runs by hand only, and refuses unless its input `confirm` is typed as `decrypt TEST`; every input but `confirm` and `base_commit` has a default, and a confirmed run decrypts TEST and is logged as one use. Results go to the maintainer as totals in the run summary, never to clinicians | Environment secrets only, never repository or organization secrets (`routing.yml`'s DEV job fails if either of the first two is visible outside `eval`): `EVAL_TEST_KEY` (the age identity: its `AGE-SECRET-KEY-1...` line, or the whole file `age-keygen` writes), `EVAL_HF_TOKEN` (read access to `<owner>/health-data-registry-ops-eval`; the routing check always needs it, TEST when its ciphertext is in the ops dataset) and `ANTHROPIC_API_KEY` (for TEST's driver). The model that answers is the config's `ci.answerer_model` (`control_plane/golive.yaml`), read by the workflow; the environment holds no model id (#720) |

Required reviewers can be added to any of them but `crawl` (and `eval`, above); a run then waits for approval, so
it may look stuck until someone approves it. Until the environments exist, GitHub creates them on the first run
with no rules and the jobs read the repository secrets, so the workflows' own checks (`verify`, `main` only)
are the only guard; they stay as defence in depth after.

An environment's secret is used instead of a repository secret of the same name, so an older, narrower `HF_TOKEN`
in `crawl` would fail every job that moves there. Until `crawl` has one, the repository secret is used. So the jobs
move in this order:

1. After the change that adds the check merges, the maintainer runs "Check crawl API keys" on `main`, and confirms
   that `crawl` allows `main` only and has no required reviewer and no wait timer.
2. The maintainer creates a new Hugging Face token for `crawl`, with read and write access to the private and ops
   datasets and nothing else, saves it there, and runs the check again. It must not be a copy of the repository's
   token, which step 7 revokes. The jobs read `HF_CRAWL_TOKEN` first, so if the repository has one,
   `crawl` needs its own `HF_CRAWL_TOKEN`: an `HF_TOKEN` there would not replace it. A dataset no run has created
   yet also reads as "not found or no access"; create it private on Hugging Face instead of changing the token.
   In `crawl-doi.yml`'s count that is the DOI crawl's state datasets (`ops-ingest-<conference>-abstracts`), which
   its first run creates if its token may create datasets. A blocked source's store is not checked.
3. The next dashboard scan on `main` writes with the token from `crawl`.
4. The other crawl, sitemap and dashboard jobs move.
5. `refresh.yml`'s `fetch`, `last-good`, `raw`, `notes`, `transform` and `clear` jobs move last. The check tests
   their one dataset (the raw archive), but **not** the private hand-off bucket (`ops-refresh-handoff`), which
   these jobs also need. `transform` reads `HF_HANDOFF_READ_TOKEN` first, so if the repository has one, it moves
   into `crawl` with the job (and into `hub-publish`, whose publish job reads it too).
6. A full refresh passes on `main`.
7. Only then, the maintainer deletes the repository-level `HF_TOKEN` (and `HF_CRAWL_TOKEN`, if there is one), after
   checking that nothing else reads it. `refresh.yml`'s publish job runs in `hub-publish`, and only its upload step
   reads `HF_PUBLISH_TOKEN`: its other steps read `HF_CRAWL_TOKEN`, else `HF_TOKEN`. So `hub-publish` needs one of
   those, able to read and write `ops-refresh-handoff` and `ops-release-gate`, and `HF_PUBLISH_TOKEN` or `HF_TOKEN`
   for the public dataset. The check does **not** test `hub-publish`'s token. `deploy-space.yml` uses `space`,
   which holds its own token. The same goes for a repository-level `HF_HANDOFF_READ_TOKEN`. Then the maintainer
   **revokes the old tokens on Hugging Face**: deleting a GitHub secret leaves the token itself working, and any
   branch's workflow could have read it. `hub-publish` and `space` must hold other tokens by then.

### Secrets and variables

Set these under Settings → Secrets and variables → Actions (or in the environments above).

**`HF_TOKEN` is the one secret** (already set). Every workflow uses it, on the upload steps only. Three optional
secrets can override it for one use each, if the maintainer later wants narrower tokens; none is needed.

| Secret | Used by | Access it needs |
|---|---|---|
| `HF_TOKEN` | Every workflow below | Write to the public dataset, the Space, and the private and ops datasets in [naming.md](naming.md) |
| `HF_HANDOFF_READ_TOKEN` (optional) | Read-only token for the step in `refresh.yml` transform that takes the lake from the hand-off bucket | Read the ops bucket |
| `HF_PUBLISH_TOKEN` (optional) | Overrides `HF_TOKEN` in `refresh.yml` publish's upload step | Write to `jtouley/health-data-registry` |
| `HF_CRAWL_TOKEN` (optional) | Overrides `HF_TOKEN` in `crawl-croi.yml`, `crawl-doi.yml`, `crawl-openalex.yml`, `fill-private.yml`, `fill-dashboards.yml`, `sitemaps.yml`, `dashboard-scan.yml`, `golden.yml` and the `refresh.yml` raw archive | Read and write to the private and ops datasets only |
| `HF_SPACE_TOKEN` (optional) | Overrides `HF_TOKEN` in `deploy-space.yml` | Write to the Space `jtouley/health-data-registry-mcp` |

| Variable | Default | Meaning |
|---|---|---|
| `HDR_HF_OWNER` | `jtouley` | Owner of the public dataset and the Space (`naming.py`) |
| `HDR_PRIVATE_HF_OWNER` | `jtouley` | Owner of every private and ops dataset (`naming.py`); every private upload is checked against it |
| `HDR_CROI_YEAR` | unset (every year the catalog lists) | CROI year or years to crawl, e.g. `2025` or `2022-2026` |

Repository names are never set by hand: they come from `naming.py` ([naming.md](naming.md)).

Before the first CROI run, the three private CROI datasets (ops, index, text) must exist on Hugging Face; they
were created on 24 Nov 2026 with only a dataset card. That workflow doesn't create them, and it fails rather
than start over if one is missing. The sitemap dataset is the exception: `sitemaps snapshot` creates it private
at run time if it is missing. Create the Space before the first deploy, with its SDK set in `space/README.md`.

## Run a workflow by hand

From the Actions tab (Run workflow), or with the GitHub CLI:

```bash
gh workflow run refresh.yml                                  # full refresh and publish (from main)
gh workflow run refresh.yml -f source=cdc_respnet            # one source now, then publish
gh workflow run crawl-croi.yml -f years=2025 -f max_requests=10  # a short CROI slice
gh workflow run crawl-doi.yml                                # every conference
gh workflow run sitemaps.yml                                 # this week's sitemap snapshots
gh workflow run discovery.yml                                # this week's dataset discovery (from main)
gh workflow run deploy-space.yml --ref v0.1.0                # redeploy a release tag; any other ref is refused
gh workflow run drift-check.yml
gh workflow run live-checks.yml                              # the live publisher checks
gh workflow run golden.yml                                   # compare the golden figures (from main)
gh workflow run golden.yml -f mode=record -f release=release-YYYY-MM-DD
gh workflow run golive-eval.yml -f datasets=cdc_tb_reporting_areas  # the maintainer only, once they have enabled it
gh workflow run branch-hygiene.yml -f dry_run=true          # preview the branch sweep, change nothing
gh run watch                                                 # follow the run you started
```

The same steps run locally from a checkout: `make refresh`, `make check-contracts`,
`uv run health-data-registry export-public --to build/release-preview` (stages and checks without uploading),
`uv run health-data-registry sitemaps snapshot --fetcher http --seed kentcounty` (it writes to
`<HDR_PRIVATE_HF_OWNER>/health-data-registry-ops-sitemaps` unless `--repo` says otherwise),
`uv run health-data-registry ingest croi_abstracts_index --no-store --years 2025 --max-requests 10` and
`uv run health-data-registry ingest idweek --no-store`.

## Open risks

- `browser_fetch.py` isn't merged; its workflows skip or fall back until it is. Check the CLI flags and step outputs still match when it merges.
- The sitemap job installs Playwright through the `browser` extra; if the Michigan PR names the extra
  differently, that step fails and the blocked issue says so.
- `--fetcher http` reads robots.txt through `crawl.Robots`, which today treats a 401 or 403 for robots.txt as
  "can't read it now" and fetches anyway ([#23](https://github.com/jtouley/health-data-registry/issues/23); `crawl.py` is also being changed in PR #19). The
  browser path (`BrowserRobots`) blocks on 401, 403 and 429.
- The keep-alive relies on the enable API resetting GitHub's inactivity timer; if GitHub changes that, push a
  commit within 60 days or re-enable the workflows by hand.
- A pending run in a concurrency group is replaced by a newer one, so a CROI slice can be skipped when the
  previous one overruns. The next schedule picks it up.
- The refresh's publish job uploads only when every source fetched; one publisher outage delays the week's
  release (the issue says so).
