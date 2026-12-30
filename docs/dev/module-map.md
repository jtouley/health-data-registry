# Module map

What each module and folder is for. [docs/architecture.md](../architecture.md) has the diagram and the data flow, and
[docs/tools.md](../tools.md) lists the tools `server.py` registers.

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

Data flow: adapter fetch → raw bytes, hash-addressed → contract-driven normalise → Parquet snapshot + manifest →
DuckDB read-only views → tools. See [docs/architecture.md](../architecture.md). [Hard rule 15](../../.claude/rules/data-handling.md#rule-15) moves every change
to a value out of the load and into staging and the dbt models; until
[#104](https://github.com/jtouley/health-data-registry/issues/104) lands, the normalise step still changes some
values on load.
