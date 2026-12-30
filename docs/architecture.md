# Architecture

> **Proposed, not yet built: [ADR 0020](adr/0020-contracted-layers-ontology-router.md).** It would answer with the
> closest data held instead of refusing, and would move answers onto the models of one gate-passed dbt build, with
> every layer named and checked, one quality engine, one ontology with conformed dimensions, and a router. This
> page describes what ships today.

The client only ever sees the tools and the helper prompts. Everything that decides what a number means lives in
reviewed contracts and metrics. Data comes from snapshots built outside the chat. Sources whose terms forbid
mirroring are fetched from the publisher onto the user's own machine and never published.

## The pieces

```mermaid
flowchart TB
    clients["Claude | ChatGPT or another MCP client"]
    server["MCP server: read-only tools and helper prompts<br/>data tools (sources, series, GBD alignment, provenance, caveats, prior work),<br/>analysis tools (rates, comparisons, trends, age adjustment, signals),<br/>publication tools; query_sql as a guarded escape hatch<br/>Every result: a CSV table, its source and version,<br/>the SQL run, a plain method line"]
    catalog["Catalog<br/>infectious disease datasets;<br/>agency, years, licence, citation"]
    semantic["Semantic layer<br/>ODCS contracts and metrics;<br/>ICD, GBD causes, FIPS, UCUM"]
    evaluation["Evaluation<br/>blind questions per dataset;<br/>held-out agencies, run in CI;<br/>gates each release"]
    duckdb[("DuckDB<br/>Parquet snapshots per dataset version,<br/>read-only views built from the contracts")]
    adapters["Source adapters, HTTPS only<br/>Socrata portals (CDC NNDSS, NHSN, RESP-NET, HAICViz); WHO GHO;<br/>later: WONDER, AtlasPlus, state and county PDFs, Census, conference abstracts<br/>A nightly check flags any source that no longer matches its contract"]

    clients --> server
    server --> catalog
    server --> semantic
    server --> evaluation
    catalog --> duckdb
    semantic --> duckdb
    evaluation -.-> duckdb
    duckdb --> adapters
```

Evaluation is not called by the server at question time. It runs in CI and gates each release; it sits in this
layer because it checks the same catalog and semantic layer the tools use.

The tools themselves, with what each gives a clinician, are listed in [tools.md](tools.md), which is generated
from the server's own registry, so it can't drift from what the server serves.

| Module | Role |
|---|---|
| `server.py` | The MCP server over stdio; registers the tools and helper prompts; turns any failure into a plain-words refusal |
| `tools.py` | The data tools: sources, datasets, series, GBD alignment, provenance, caveats, prior work (the conference abstract index), unloaded data and guarded SQL; CSV by default ([tools.md](tools.md) lists every tool) |
| `analysis.py` | The analysis tools: rates, comparisons, trends, age adjustment and signals, with the source's own flags carried through |
| `data_findings.py` | What a copy's data checks found, said as facts about the publisher's data from the semantic model's `data_findings`: in an answer where it bears on the figures asked for, and all of it in `describe_dataset` |
| `publisher_advice.py` | What a publisher advises against (comparing places or years, reading a trend), said once beside an analysis answer, from the semantic model's `publisher_advice`; and the contract constraints its `constraint_notes` declares, beside every answer that gives those figures |
| `stats.py` | The statistics `analysis.py` uses, standard library only, each method with its published source |
| `revisions.py`, `worksheet.py` | `compare_publications`: one year's running total as two weekly tables printed it, and its opt-in review worksheet |
| `publication.py` | `get_publication_outlook`: per-conference base rates from `publication_base_rates.yaml` |
| `format_choice.py` | `choose_output_format`: a repeatable choice over output formats from `format_rubric.yaml` (a draft awaiting the maintainer's review) |
| `helpers.py` | The clinician helpers, one per step from setup to pitch, served as MCP prompts; [helpers.md](helpers.md) is generated from it |
| `registry.py` | Loads and cross-checks `catalog/<id>.yaml`, `contracts/<id>.odcs.yaml` (ODCS v3.2.0) and `semantic/<id>.yaml` |
| `query.py` | The read path: attaches snapshots read-only, compiles semantic-model metrics to SQL, runs guarded SQL, wraps every answer with its provenance |
| `sql_guard.py` | Checks `query_sql` statements: one read-only SELECT, allowlisted functions, declared joins only |
| `staging.py`, `transform_gen.py` | The one contract-driven typed projection, and `make contracts`, which writes the dbt project's staging and intermediate models and tests from the contracts |
| `quality.py`, `release_gate.py` | Each contract's quality rules on every snapshot and live read; the gate that serves a hub release only after a clean dbt build of its pinned inputs |
| `store.py` | The lake: raw bytes by sha256, snapshots partitioned by source and run date with manifests, the `LATEST` pointer, the fetch log; the gate adds `builds/<build_id>/build.json` and `builds/LATEST` |
| `build_manifest.py` | The build manifest ([ADR 0017](adr/0017-immutable-raw-reproducible-builds.md)): `pin-build` pins every input before dbt runs, re-hashing every raw file a snapshot cites, and `digest-build` digests the tables dbt wrote; on a pass the gate writes `builds/<build_id>/build.json` once, with its verdict and that digest; export-public publishes it as the release's `build.json` |
| `crawl.py` | Fetch one source into a lake: every attempt logged, raw bytes kept, one snapshot |
| `publish.py` | `export-public`: hub release with cards, licence texts, Parquet and `manifest.json`; listed-not-hosted cards; pre-publish checks; upload and `release-<run date>` tag |
| `hub.py` | The hosted read path: immutable hub release, sha256 check, fail-closed contract check, bounded cache |
| `hosted.py`, `deadline.py`, `isolation.py`, `paging.py` | `serve --http` for the claude.ai connector: one deadline per call, queries in a resource-limited child process, long answers in pages, content-free counters |
| `live.py` | Restricted-licence sources (WHO GHO): read live from the publisher per question and run through their compiled dbt models (`live_models.yml`), in memory; it writes nothing itself |
| `kept_live.py` | Live sources' intermediate and mart tables: saved privately by `keep-live.yml`, never raw and never published; answers come from them |
| `product.py` | Reads the ODPS data product (`contracts/health-data-registry.odps.yaml`) and its output ports |
| `fetch.py` | HTTPS-only fetches to catalogued, publicly routable publisher hosts |
| `geo.py` | One place whatever the publisher calls it; GBD location names |
| `evaluation.py` | Sealed blind sets, the scorer and the release gate |
| `adapters/` | The generic adapter types ([ADR 0016](adr/0016-crawler-factory.md)): `socrata`, `odata` (WHO GHO), `https_csv`, `https_file`, `html_table`, `pdf_table`, `tableau`, `doi` and `dashboard_export`, each registered with its declared capabilities |
| `ratchet.py` | CI only, not used by the server: the Trusted gate's ratchet, which fails a pull request that weakens the checks guarding `main` ([dev docs](dev/README.md#the-trusted-gate)) |
| `cli.py` | `serve`, `refresh <dataset>\|--all`, `fetch <source>`, `export-public --to`, `check-contracts`, `validate`, `eval`, `pin-build`, `digest-build`, `gate`, and one command per tool; `health-data-registry --help` lists them all |

## Data flow

```mermaid
flowchart LR
    pub["Publisher host<br/>(catalogued, HTTPS)"] -->|adapter fetch| raw[("Raw bytes<br/>addressed by sha256")]
    raw -->|normalise, driven by the contract| snap[("Parquet snapshot<br/>+ manifest")]
    snap --> views["DuckDB<br/>read-only views"]
    views --> tools["Tools"]
    contract["contracts/&lt;id&gt;.odcs.yaml"] -.-> raw
    contract -.-> views
    model["semantic/&lt;id&gt;.yaml"] -.-> tools
```

1. **Adapter fetch.** `refresh <dataset>` (a scheduled job or a person) calls the dataset's adapter. `fetch.py`
   allows only the publisher hosts in the catalog, over HTTPS. Primary sources only
   ([ADR 0002](adr/0002-primary-sources-only.md)).
2. **Raw bytes, hash-addressed.** Each response is stored as-is under its sha256, with its source URL and
   `retrieved_at`, before any parsing ([ADR 0005](adr/0005-raw-fetches-hash-addressed.md)).
3. **Contract-driven normalise.** The contract says what each column means: types, units, codes, missing-value
   codes and total rows. Normalising applies only those facts. A layout that doesn't match the contract fails the
   refresh; nothing is guessed, and no model output is stored as data
   ([ADR 0006](adr/0006-no-llm-extraction.md), [ADR 0007](adr/0007-odcs-contracts-and-semantic-models.md)).
   [ADR 0015](adr/0015-elt-raw-data-stored-as-sent.md) (proposed) moves every change to a value out of this step
   and into staging and the dbt models; until [#104](https://github.com/jtouley/health-data-registry/issues/104)
   lands, this step still changes some values on load.
4. **Parquet snapshot and manifest.** Each run writes a new dataset version under
   `datasets/<id>/<snapshot_id>/`: `data.parquet`, `data.duckdb` and a `manifest.json` that lists the raw hashes, source URLs, `retrieved_at`, the contract and semantic model versions, and the sha256 of `data.duckdb` and `data.parquet`.
   Each time the server connects, it checks the dataset id, snapshot id, contract version, owner and the sha256 of
   `data.duckdb` (the file it attaches); `export-public` checks both files before publishing. The manifest sits
   beside the data, so the hashes catch damage, not tampering. Snapshots live
   in the lake (`$HDR_LAKE` as a full path, else a per-user data folder, never the working folder) and, for redistributable sources, may be published to a public
   Hugging Face dataset ([ADR 0009](adr/0009-licences-decide-mirroring.md)).
   The typed projection lives in one place (`staging.py`), on the lake path and the live path alike. A number
   column accepts only a plain decimal number (after the contract's digit grouping and percent sign): `nan`,
   `inf`, `1_000`, a number too large to hold, or a fraction in a count leaves the cell empty.
   So does any other value that can't be read as its type, and an empty required one. The row is kept, the value
   is listed as sent in the review queue and the answer says how many rows are affected
   ([ADR 0029](adr/0029-ingestion-gets-the-data-in.md)). A declared field that no record carries is reported the
   same way (a column the contract marks `mayBeEmpty` is exempt).
   The dbt project in `transform/` (dbt-duckdb) reads, from `raw_records/<id>/<snapshot_id>.ndjson`
   (`dbt_raw.py`, a dbt-duckdb plugin), the full load the build's pin names: `pin-build` resolves each dataset's
   `LATEST` pointer once before dbt runs and records the snapshot id and the records file's sha256. The plugin
   copies each pinned file into a private folder, hashing it as it copies, refuses a copy whose bytes don't
   match, and has dbt read the copy. dbt runs with the pin's build id in `DBT_ENV_CUSTOM_ENV_HDR_BUILD_ID`,
   which the plugin checks against the pin and dbt writes into its run record (without a pin, a quick local run
   reads the load `LATEST` names, and the gate holds such a run). The plugin loads each source once per dbt run,
   however many models and tests name it (dbt-duckdb on its own would load it again for each). When the build passes, the release gate writes
   the build manifest, `builds/<build_id>/build.json`: the pinned inputs (snapshot ids, raw and records sha256s,
   the owner-decision export, contract and semantic versions and hashes, the dbt project's files, the git commit
   and any uncommitted change, `uv.lock`, Python, dbt and DuckDB versions, dbt vars) and the gate's verdict by
   check. The build id is the hash of the pinned inputs, so a rebuild of the same inputs writes the same bytes;
   times, thread count and dbt's run id go to the gate's run log (`ops/builds.jsonl`). The file is written once
   and never rewritten; a hold writes none and removes `builds/LATEST`. The hub release carries it as
   `build.json`, `manifest.json` and each source's manifest name its build id and sha256, and `get_provenance`
   reports them. The server reading a hub release downloads `build.json` once, checks its sha256, its layout and
   that its build id is the hash of its pinned part, and refuses the release's sources if any check fails. The private-tier sources (catalog `models: private_tier`: the four conference abstract indexes)
   get the same generated staging and intermediate models and two generated marts: `fct_research_abstracts`,
   which never carries an abstract's text, and `fct_research_abstract_tags`. They read each source's private
   store (`lake/private/<id>/`, complete partitions only) through the `private_raw` source. Each of these
   models is off unless the build sets the `private_tier` var, and each builds into its own `private` schema.
   `pin-build --private-tier` pins each private store's partitions by sha256. The gate holds any build that
   turns the private tier on, whether by `--vars`, by `transform/dbt_project.yml` or by a model tagged
   `private`, so such a build is never released. Every staging row carries its
   snapshot id and raw sha256. A source with no load to read is empty, with a warning, so the rest still
   builds. Staging models are generated from the contracts by `make contracts` and type the load: no row is
   dropped or deduplicated, and a declared key that repeats fails a test. A source may also name staging
   extensions (ADR 0016), such as `wide_to_long` or `mmwr_week_ending`. They run in the one shared projection
   (`staging.py`), so the lake, the live read and the dbt model apply the same SQL. They may reshape, and so change
   the grain (one raw row makes a declared number of rows, checked on load), or parse a period into one declared
   field from the values they read by a documented rule, keeping those values as sent (`mmwr_week_ending` adds the
   Saturday that ends each published MMWR week, given as its MMWR year and week number, by CDC's MMWR week rule),
   or add columns that say what a row's printed labels stand for, by declared patterns (`label_columns`),
   but they never change a published value or filter a row; the contract's
   primary key includes any field they add to the grain. Business rules go in intermediate models (also
   generated from the contracts), review queues in `flag_*` models, and dimensions and one fact per source in
   marts. Each raw load is written once in the lake it lands in, records first, then a
   `<snapshot_id>.meta.json` naming its fetches (URL, route, the browser capture URL for a dashboard, time,
   sha256), robots overrides and its load mode (`rawLoad`: snapshot; an incremental load is refused until
   staging supports it). In the weekly refresh each run starts from a fresh lake, so the records and their
   metadata outlive the run only in the private raw archive, beside the raw bytes and fetch
   logs.
   Each contract's quality rules run on every snapshot and live read (`quality.py`) and, as named dbt tests,
   in the transform build. Contract SQL passes the same single-SELECT guard as `query_sql` when the contract
   loads, and snapshots are checked on a read-only connection. A failed warn-severity check is a caveat on
   answers, and so is a failed error-severity check. A copy with no rows, an error-severity value rule with no
   values to judge, or a rule that can't run keeps `LATEST` where it is and stops export-public
   (`QualityBlocked`); a rule that can't run is kept apart for maintainers. A kept snapshot is judged again by the contract's current rules on every refresh and
   export. The weekly refresh publishes a hub release only when the release gate (`release_gate.py`) finds a
   complete build (every model built, at least one test run) with no failed or skipped node, no check that
   couldn't run, no failed unit test and no failed check of what the project's own SQL built (rows kept, one row
   per key). A failed check of a publisher's values qualifies the release and opens an issue. Otherwise the release already served stays. The gate's state
   (`SERVING`, `builds.jsonl`, `serving_log.jsonl`) is kept between runs in the private ops dataset
   `<owner>/health-data-registry-ops-release-gate` (docs/dev/automation.md).
5. **DuckDB read-only views.** `store.py` builds views over the snapshot from the contract. Connections are
   read-only.
6. **Tools.** `get_series`, `get_aligned_with_gbd` and the other tools compile semantic-model metrics to SQL over
   the views, so the aggregation rules apply; `query_sql` runs a guarded read-only statement ([ADR 0008](adr/0008-governed-sql-and-metrics.md)). Every result returns the provenance from
   the manifest ([ADR 0003](adr/0003-provenance-on-every-result.md)).

Sources whose terms forbid mirroring, such as WHO GHO, are never published. A scheduled job reads each and saves
its intermediate and mart tables privately (`kept_live.py`), never the raw response; the hosted server answers from
those and reads no publisher during a question. A local install has no access to them, so it reads the publisher
for each question and holds it in memory for a few minutes (`live.py`). Each has the same
staging, intermediate and mart models as a stored source, generated by `make contracts`; the server runs their SQL,
compiled once into `live_models.yml`, in an in-memory DuckDB on each read and answers from the mart. That file names
the sha256 of the exact source and mart contract texts each model was compiled from, and of the SQL its catalog
entry's staging steps make, and a read whose installed files differ is refused in plain words, before anything is
read. The SQL text itself isn't compared. The hand-written marts over stored reads (`derived` in the same file) are
outside this check: they name only their contract's version, and nothing compares it when they are built or read.
The generated-files check in CI is what keeps them current. On the lake those
models are switched off; `make transform` builds and tests them on synthetic rows ([ADR 0009's note](adr/0009-licences-decide-mirroring.md#note-2-december-2026-live-only-sources-are-modelled-in-memory)).
GBD never enters this flow; it is reached through the IHME connector ([ADR 0004](adr/0004-aligned-data-no-gbd-verdicts.md)).

## What runs where

| Where | What |
|---|---|
| Scheduled job (weekly) | `refresh --all` for redistributable sources; contract checks; a PR when a source changes shape |
| CI (every PR, nightly) | lint, types, the tests, the dbt build on the synthetic fixtures |
| Other scheduled jobs | The live publisher checks (nightly), and the crawls, the saved-document watch and the rest: [docs/dev/automation.md](dev/automation.md) lists each with its time |
| Release | The held-out blind evaluation, once; the release bar is at most 2% wrong among answered and at least 80% right among answerable |
| User's machine | `health-data-registry serve` over stdio; `refresh` into the user's own lake; no telemetry |
