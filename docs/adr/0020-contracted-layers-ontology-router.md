# 0020. Answer with what we hold: contracted layers, one ontology, one quality engine and a router

- **Status:** Proposed
- **Date:** 2026-11-28; the description of `main` updated 2026-12-11 (the decisions are unchanged)
- **Spec:** none; the maintainer's decisions of 27 Nov 2026 in issue
  [#283](https://github.com/jtouley/health-data-registry/issues/283) (release blocker), the "United States"
  decision of the same day (recorded in [#223](https://github.com/jtouley/health-data-registry/issues/223)'s
  description), and the maintainer's restatement of the core architecture of 28 Nov 2026
  ([#283 comment](https://github.com/jtouley/health-data-registry/issues/283#issuecomment-7230596262))
- **Supersedes in part, once accepted:** [ADR 0001](0001-crawl-outside-claude.md)'s "the server reads only
  snapshots" (it reads gate-passed builds); in [ADR 0017](0017-immutable-raw-reproducible-builds.md) (proposed),
  the section 6 rows where a data failure blocks `LATEST` or publishing (already superseded in principle by
  [ADR 0018](0018-show-everything-qualify-dont-decide.md))
- **Related:** [ADR 0003](0003-provenance-on-every-result.md) (provenance on every result),
  [ADR 0004](0004-aligned-data-no-gbd-verdicts.md) (GBD-aligned data, no verdicts),
  [ADR 0007](0007-odcs-contracts-and-semantic-models.md) (contracts and the contract facts rule),
  [ADR 0008](0008-governed-sql-and-metrics.md) (governed SQL and metrics),
  [ADR 0009](0009-licences-decide-mirroring.md) (licences decide mirroring),
  [ADR 0015](0015-elt-raw-data-stored-as-sent.md) (ELT, proposed), [ADR 0016](0016-crawler-factory.md)
  (the factory pattern), [ADR 0017](0017-immutable-raw-reproducible-builds.md) (builds, proposed),
  [ADR 0018](0018-show-everything-qualify-dont-decide.md) (qualify, don't decide)
- **Tracked in:** the epics [#337](https://github.com/jtouley/health-data-registry/issues/337) (conformed
  dimensions and one ontology), [#338](https://github.com/jtouley/health-data-registry/issues/338) (one mart per
  published dataset), [#339](https://github.com/jtouley/health-data-registry/issues/339) (one quality engine),
  [#340](https://github.com/jtouley/health-data-registry/issues/340) (data products),
  [#341](https://github.com/jtouley/health-data-registry/issues/341) (one read path and the router) and
  [#342](https://github.com/jtouley/health-data-registry/issues/342) (the eval gate)

This record is a proposal for the maintainer's review. The maintainer's decisions it builds on (#283, #285) are
quoted where they are used; the design that serves them is not yet accepted, and nothing here describes how the
server works today until the pull requests that implement it land.

"Hard rule N" means rule N in [CLAUDE.md, Hard rules](../../CLAUDE.md#hard-rules). "Silver" means the staging
and intermediate models together. File pointers are to `main` as of 11 Dec 2026 unless a pull request is named.

## Decision 0. Product principle: answer with what we hold

The maintainer's words: "We are product driven. Physicians need to use this. We don't know how all the data may
be useful to them, and they can't get 'I don't have an answer to that' when we have all kinds of data pulled in,
categorized, with contracts, context layers and semantics."

- **Fall back, don't refuse.** When no data product or mart fits a question, the router drops to silver, then
  raw. It uses the contracts, the ontology and the semantic models to find whatever related data exists. It
  answers with the closest data held, qualified: its layer and checks, what is missing, and how it differs from
  what was asked. It then suggests the next question.
- **"No data held" only when nothing can answer.** This outcome is defined once, here: the router, widening as
  far as decision 4 allows (through the ontology and the coverage fact), finds no rows for the condition, the
  place and the time together. Data held for one or two of them alone is not an answer, but the reply lists it
  as what is held nearby, then hands off: the IHME GBD connector or its pathogen route (ADR 0004), PubMed, and
  `propose_source` (decision 5). The reply reads: "We hold no data on \<condition\> for \<place\> in
  \<years\>." followed by that list.
- **Qualify, don't decide** (ADR 0018). A fallback answer never claims to be what was asked. It says what it is.
- **The measure of success** is the "no data held" share, defined once: among evaluation questions labelled as
  having data held (rows that answer them, after decision 4's widening), the share whose reply is "no data
  held". It should fall release over release, while answer correctness holds the release bar (decision 4 says
  where it is tracked).

Everything below serves this principle. The router (decision 4) is where it is enforced.

## The architecture

The server holds all the data it serves, categorized, with a contract at every layer. Each layer carries its own
context, its own semantic model and its own quality checks, and every layer refers to one ontology. A router knows
which kinds of question each layer's models answer. It sends each question to the highest layer that can answer it
and falls back layer by layer (decision 0). Every layer an answer reads comes from one build that the release gate
passed.

```mermaid
flowchart TB
    q["Clinician's question, structured by the client:<br/>question kind, condition, measure, places, years"]
    router["Router<br/>reads each layer's declared question kinds and the coverage fact;<br/>falls back: data products, marts, silver, raw, then hand-off"]
    handoff["Hand-off<br/>PubMed, IHME GBD connector,<br/>with what is held nearby"]
    subgraph build["One gate-passed build (ADR 0017)"]
        products["Data products<br/>ODPS output ports: curated views<br/>grow with usage"]
        marts["Marts: conformed dims and facts<br/>place, time, condition, measure, population group, source<br/>every row and attribute a source publishes"]
        silver["Silver: staging and intermediate<br/>typed, keyed, total rows flagged, labels mapped"]
        raw["Raw<br/>as the publisher sent it (hard rule 15)"]
    end
    ontology["One ontology<br/>GBD names, the condition crosswalk (FHIR ConceptMap),<br/>dim_place keys, code systems as licences allow"]
    answer["Answer<br/>rows, layer, model, build id,<br/>each check by rule id, qualifications, provenance"]

    q --> router
    router --> products
    router --> marts
    router --> silver
    router --> raw
    router -.->|nothing touches the question| handoff
    queue["Source request queue<br/>propose_source: metadata only;<br/>an agent session triages, profiles<br/>and drafts the source PR"]
    router -.->|a source we don't hold| queue
    queue -.->|accepted and merged| raw
    raw --> silver --> marts --> products
    ontology -.-> products
    ontology -.-> marts
    ontology -.-> silver
    products --> answer
    marts --> answer
    silver --> answer
    raw --> answer
```

| Layer | What it holds | Contract | Semantic model declares | Quality checks |
|---|---|---|---|---|
| Raw | The publisher's bytes and records exactly as sent (hard rule 15) | The loose raw contract (`_raw_sources.yml`) | Provenance and fields as sent | Integrity: each sha256 matches its object (#269, #277); the record count matches the manifest; the expected fields are present; has-rows |
| Silver | Typed, keyed, total rows flagged, labels mapped | Each `stg_*` and `int_*` model's ODCS contract | Exploration of the source's own columns | The contract's ODCS quality rules, key uniqueness, fill rates, reconciliation with raw (#240) |
| Marts | Conformed dims and one fact per published dataset, spanning every row and attribute | Each `dim_*` and `fct_*` model's ODCS contract | Counts, rates, trends, comparisons, signals, coverage, exploration | Everything silver has, plus product tests: business-logic unit tests and accepted values |
| Data products | Curated views over the facts, one per ODPS output port | The port's ODPS entry and the view's ODCS contract | The question kinds the port is curated for | The mart's checks, plus the port's own product tests |

Decisions 1 to 5 are the parts of this architecture: the layered read path, one quality engine, one ontology with
conformed dimensions, the router, and demand-driven ingestion of sources we don't hold yet.

## Context

The maintainer flagged four things that are drifting apart. This is where each stands on `main`.

1. **Read path.** `query.Engine.connect` serves a stored source from a lake snapshot (`data.duckdb`) or from a hub
   release Parquet file (`hub.Hub.snapshot`: the snapshot's own table, byte for byte). Neither is a dbt model.
   - Every catalogued source now has generated staging, intermediate and mart models, or a reasoned declaration in
     its catalog entry (#338). The marts declare how they key to the conformed dimensions (`conformedDimensions`)
     and carry a `place_key` in `dim_place`'s grammar. No stored source's answer reads them, and the semantic models
     still name the snapshot's columns, which the marts rename (#261, #265).
   - The live-only sources (WHO GHO, the Detroit dashboards, the MDHHS measles map) already answer from their
     mart. `live.run_models` runs their staging, intermediate and mart SQL in memory on each live read (the
     maintainer's decision of 2 Dec 2026). That SQL is compiled by `make contracts` into `live_models.yml` and
     shipped in the package, not taken from a gate-passed build. Private-tier sources are still staged in Python
     (`staging.stage_checked`).
   - Builds are pinned and gated. `pin-build` pins every input before dbt runs (`build_manifest.py`, ADR 0017
     section 2), and `dbt_raw` reads only the loads the pin names; the gate holds a run that read `LATEST`
     instead. The `gate` command (`release_gate.py`) passes a hub release only after a complete, clean
     `dbt build` of those inputs, and writes `builds/<build_id>/build.json`. `export-public` publishes it with the
     release, and `get_provenance` names it. So a release says which build passed, but the data files it serves
     are still the snapshot tables, not that build's models.
2. **Quality.** Contract rules run through two engines. `quality.run_rules` measures them in Python on every lake
   snapshot (`staging.check_snapshot`) and on every live and private read (`staging.check_rules`, which a live-only
   source runs on its intermediate model, as dbt does). `transform_gen.quality_tests` turns the same `measure_sql`
   into `odcs_check` dbt tests. #240 added dbt-expectations checks from `dq_checks.CHECK_TYPES`, which
   `quality.run_rules` skips, so live and private reads never run them. The release gate still holds a build on
   any failed error-severity test; #243 turns that into a qualification (ADR 0018).
3. **Places and coverage.** Place keys live only in `geo.py`, where Puerto Rico is a state. Every catalog entry
   keeps its `geography` list by hand, and `list_sources`, `search_datasets`, `suggest_datasets` and
   `analysis.py` read it as coverage. `coverage.declared_coverage` (#185) reads place coverage from each
   contract's `conformedDimensions`, untyped, from `contract.raw`; the contracts' `geographyBasis` is still prose.
   `dim_place`, a typed coverage block and the coverage models are in #290, not yet merged (#223).
4. **Routing.** `suggest_datasets` and `get_series` decide fit by matching words: `tools._tokens`, `_STOP`,
   `STOP_WORDS`, `_GEO_WORDS`, `_haystack`, `catalogued_labels`, the capitalised-word reader `tools._unplaced`,
   and `Series.asked_with` (#244). `coverage.ABBREVIATIONS` and `coverage.GENERIC_WORDS` moved out of code into
   `routing_vocabulary.yaml` (hard rule 16), but they are still word lists. Each new source adds words to them. A
   routing check (`eval/routing.py`) fails a pull request that ranks any development question's expected dataset
   lower, so routing changes are measured, but fit is still decided by words.

Two more things on `main` bear on this record:

- **The go-live gate** (hard rule 17, `golive.py`). The hosted server serves only datasets whose exact contract
  text passed three newly written question sets with every question answered (`Engine._obtain` refuses the
  rest). That already makes "answer every question" a release condition per dataset.
- **Content-free counters** on the hosted server (#486, the maintainer's decision of 9 Dec 2026): tool, outcome
  (answered, or the refusal kind) and latency, kept in memory and written to the server's own log hourly. No
  question content is kept or sent anywhere.

## Decision 1. A layered read path from one gate-passed build

### The decision

- **Every answer reads one build.** The server reads the models of one build the release gate passed (ADR 0017's
  `builds/<build_id>/`), and every layer an answer touches comes from it. The gate holds a build when a model
  failed to build or any layer's check has no result (#222). A check that ran and failed does not hold it: the
  answer carries the failure as a qualification (ADR 0018, #243).
- **Facts span the full range of the data.** Each published dataset has one fact in the marts, keyed to the
  conformed dimensions (decision 3), holding every row and every attribute the source publishes, not only the
  ones popular questions use.
- **Data products are curated views on the facts.** Each ODPS output port is one view with its own contract and
  product tests. Ports grow with usage, under the promotion rule below.
- **Every layer is served.** The router (decision 4) sends a question to the highest layer that declares its
  kind: data products, then marts (a source's fact), then silver (exploration, `describe_dataset`, a column the
  fact doesn't carry yet), then raw (a field as sent, provenance).
- **Every answer names its layer.** The envelope (`query.envelope`, `query._source`) gains `layer`, `model`,
  `build_id`, and `checks`: each check on that model in that build, by rule id, with its status (pass, warn,
  fail, not evaluated). A raw-layer answer also says "These figures are as the publisher sent them; we checked
  only that they arrived intact."
- **The envelope is for the client and the scorer; the reply is for the physician.** The reply describes the
  layer and the checks in plain words, such as "as the publisher sent them, checked only that they arrived
  intact", and never names a layer, model, build id, hash, snapshot id or contract version (hard rules 12 and
  17). Those stay in the envelope and in `get_provenance`, for when they are asked for.
- **Semantic models point at models, not sources.** Each metric and series names the dbt model it reads
  (`model: fct_cdc_haicviz_isa`). Its dimension and measure names are that model's column names, so there is one
  vocabulary (#236). `registry.py` refuses a semantic model whose columns are not in the named model's contract.
- **`query_sql` reads models by name.** Tables are model names: data products, marts and silver by default, raw
  by naming it. Each model's columns come from its ODCS contract (every layer has one, #131). For one release a
  bare `<source_id>` resolves to that source's staging model, with a caveat that says so.
- **Stored sources** come from the build's DuckDB file on a maintainer's lake, or from the hub release, which
  publishes the build's per-model Parquet files instead of the snapshot's `data.parquet` (ADR 0017 section 3).
- **Live sources** (restricted terms) are in the dbt project. Their models are generated and tested on synthetic
  fixtures in CI, and their raw source is empty in every stored build; `main` already has this for the live-only
  sources. At question time the server runs the gate-passed build's compiled SQL (dbt's `target/compiled`,
  shipped in the build and the release, in place of today's `live_models.yml` from the package) over the live
  records, in memory, for whichever layer the question needs, with the same compiled checks (decision 2).
  Nothing is written to disk (ADR 0009). Private-tier sources take the same path.
- **Provenance (hard rule 8) carries through by row.** Every model keeps `_snapshot_id` and `_raw_sha256` on each
  row, under one name across marts (#261). The answer's source block lists, for each snapshot id in the rows
  returned, the source URLs, `retrieved_at` and the sha256 of the raw bytes from that snapshot's manifest as
  `build.json` pins it, plus the build id, the model and its contract version. An aggregate answer (a rate, a
  trend) that returns no rows lists the same for every snapshot its figure read. A fact that unions sources
  lists each one. A live answer names
  the live snapshot id from `live.fetch_live` and the build whose compiled SQL ran.

### The promotion rule: when a question pattern becomes a data product

A question pattern gets its own data product when **either**:

- a consumer needs a stable port for it: a new ODPS output port is proposed; or
- the pattern recurs: it appears in the evaluation's development set, a helper journey (such as `make smoke`), or
  two or more clinician issues. There is no telemetry (hard rule 6). The hosted server's content-free counters
  (#486) show which tools and refusal kinds recur, but never the question. So a question pattern is counted only
  from the three sources above: the development set, a helper journey and clinician issues.

The promotion pull request adds the curated view with its ODCS contract and product tests, repoints the semantic
series at it with `model:`, adds the ODPS port, and adds a test that the series returns the same rows from the
view as from the fact (or from silver, if the fact doesn't carry the column yet) on the fixtures. If a number
changes, the pull request says which and why. A port is never removed without a pull request that says so.

### What changes from today

| File | Change |
|---|---|
| `query.py` | `Engine.connect` attaches the build's models instead of snapshots; `compile_metric` reads `series.model`; `envelope` and `_source` carry layer, model, build id and checks; `query_sql` allows model names |
| `hub.py`, `publish.py` | Releases already carry `build.json` with the gate's verdict; they add per-model Parquet, the compiled SQL and the build's check record, and `Hub.snapshot` becomes a per-model read |
| `live.py` | Live-only sources already run compiled model SQL (`run_models`); they take it from the build instead of `live_models.yml`, and private-tier sources move onto it from `staging.stage_checked` |
| `registry.py` | `Series.model` and `Metric.model`; semantic columns checked against the model's contract |
| `sql_guard.py` | Allowed tables are models; raw needs naming |
| `transform_gen.py` | Private-tier sources get generated models, as live-only sources already have. (`dbt_raw` already reads only the loads the build's pin names, ADR 0017) |
| `store.py`, `staging.py` | `build_snapshot` keeps writing raw and the manifest; its typed `data.duckdb` stops being served (ADR 0017 section 8) |
| `transform/models/marts/` | Already one generated fact per published dataset (#338); each keeps every row and attribute and joins the conformed dimensions once they exist (decision 3) |
| `contracts/health-data-registry.odps.yaml`, `product.py` | Each output port names its curated view and that view's contract version (#76) |
| `semantic/*.yaml` | Each series names its model; names follow the model's columns |

### Migration order

Each step is one pull request on the usual cycle, and main stays green after each. No snapshot is rewritten: old
snapshots stay raw inputs that builds read by hash (hard rule 15).

1. Mart conventions (#261): one provenance column naming, generated status columns. No reader changes.
2. The per-model release (ADR 0017 section 3). Build manifests are done (#206): `pin-build`,
   `builds/<build_id>/build.json`, and the manifest published with each release.
3. `Series.model` and `Metric.model`, defaulting to the staging model. A golden test (`tests/golden`) shows the
   staging model returns what today's snapshot table returns on the fixtures.
4. `Engine` reads the build; the envelope names layer, model, build id and checks. `<source_id>` stays an alias.
   Lake pins (`lake_pins`) for older pages keep reading their snapshot until it ages out.
5. One pull request per source: its series repointed at its fact (every source has one, #338), with the
   contract wording that describes today's read path updated (#525) and the publisher's provisional marks
   carried into the fact (#534).
6. Data products: today's one-port-per-source ODPS file becomes curated views, each by the promotion rule.
7. Live-only sources already run compiled SQL (2 Dec 2026); they move onto the build's, and private-tier sources
   follow. `staging.stage_checked` and the Python serving copy are retired once every source is on step 4.
8. Drop the `<source_id>` alias.

### What it closes or supersedes

- Closes #283 when step 7 lands, and #265 and #261's read-path part (which absorbed #236) when their series read
  the facts.
- Carries out #131's per-layer contracts and "every source has a fact". #131 was closed as superseded by the
  maintainer's decisions on #283: every layer is served and qualified, not raw and staging only as a fallback.
- #261 is step 1.

### Open questions for the maintainer

1. Does the hub release publish raw-layer files for redistributable sources, or does raw stay on the maintainers'
   lake and in the private raw archive, with silver the lowest layer clinicians can read?
2. Is the promotion threshold right: a proposed port, the development set, a helper journey, or two clinician
   issues?
3. A user who runs `refresh` on their own machine (the "What runs where" table in
   [docs/architecture.md](../architecture.md)) would then need dbt to serve. Is dbt-duckdb a server dependency,
   or does local `refresh` become a maintainers-only command?

## Decision 2. One quality engine

### The decision

- **Rules are declared once**, in the ODCS contract of the layer they check, and in the ODPS entry for a port's
  product tests. Nothing else declares a check.
- **One contract-bound factory compiles them.** `transform_gen.py`, with `dq_checks.CHECK_TYPES` (from #240) as its
  one registry, turns every declared rule into a named dbt test: `odcs_check` for SQL rules, dbt-expectations for
  ranges, reconciliation and freshness (#240), and dbt's own tests for keys and accepted values. A new kind of
  check is one registry entry, ADR 0016 style, never a new code path.
- **Every layer gets its own checks,** as the table under [The architecture](#the-architecture) sets out: raw
  integrity, silver's contract rules and reconciliation, and the marts' and data products' product tests.
- **Stored and live data run the same compiled SQL.** A stored build's results come from dbt's
  `run_results.json` and go into the build's check record. A live or private read runs the same compiled test SQL
  from the build over its in-memory tables and writes the same record.
- **Qualify, don't decide (ADR 0018).** A check that ran and failed travels with the answer as a qualification
  citing its rule id. A check that never ran holds the build, or refuses a live table for that question (#222).
  Business-logic unit tests run on fixtures in CI, so a failing one never reaches a build.
- **`quality.py` shrinks to judging.** It keeps the verdict logic (`QualityReport`, `expected_ids`,
  `unchecked_message`) over the check record. Its measuring engine (`run_rules`, `measure`, `measure_sql`,
  `condition_sql`) moves into the factory or goes.

### What changes from today

| File | Change |
|---|---|
| `quality.py` | Rule parsing moves to `registry.py`; measurement moves to the factory; judging stays |
| `transform_gen.py`, `dq_checks.py` | The one factory: raw integrity checks and product tests join the generated tests |
| `staging.py` | `check_snapshot` and the checks in `stage_checked` go once nothing serves the snapshot copy |
| `store.py` | `_promote` judges the snapshot by raw integrity only; silver and mart checks belong to the build |
| `release_gate.py` | `expected_from` expects every layer's checks; only checks that never ran and models that failed hold a build |
| `live.py`, `query.py` | Live and private reads run compiled tests and judge them with `quality.py` |

### Migration order

1. Done in #240: dbt-expectations checks are declared in the contracts under one registry.
2. Raw integrity checks are declared and generated (#269 first, then #277).
3. The release gate holds only on checks that never ran or models that failed to build (#243). Data failures
   become qualifications in the check record.
4. Live and private reads run compiled tests (with decision 1, step 7). Until then they keep `run_rules`, and
   their answers say that the dbt-expectations checks did not run on that read.
5. Remove `quality.run_rules`, `staging.check_snapshot`, and the snapshot judging in `store.py` beyond raw
   integrity.

### What it closes or supersedes

- Closes #225 (quality records on every mart, cited in answers) and #243.
- Completes #240's follow-up that the read path skips `custom` rules.
- Supersedes the "Contract quality rules, severity error: data failure" row of ADR 0017 section 6.

### Open questions for the maintainer

1. A publisher's own repeated key fails silver's uniqueness test. Under ADR 0018 that qualifies the answer. Does
   it still hold the build, since a fact's joins to the dimensions would double the rows?
2. Freshness on a live read: does the live table carry the same SLA checks as a stored build, or a lighter set?

## Decision 3. One ontology and conformed dimensions

### The decision

- **One ontology maps conditions, measures and places across sources.** It holds GBD cause and location names,
  the condition crosswalk (a FHIR ConceptMap, kept as a control-plane export that a maintainer reviews, ADR 0017
  section 1), and code systems as their licences allow (SNOMED CT stays optional and unbundled, ADR 0007). The
  semantic model of every layer refers to its terms; no layer keeps its own list of names.
- **The conformed dimensions are marts built from it:** `dim_place`, `dim_time` (the MMWR calendar,
  `mmwr_calendar`, and years and seasons), `dim_condition`, `dim_measure`, `dim_population_group` and
  `dim_source`. Each has an ODCS contract in `contracts/models/`. Their inputs are catalogued sources and
  contracted control-plane exports; there are no seeds.
- **`dim_place` is the only source of place keys.** It holds each place's key, level (nation, state, territory,
  county, city, country, WHO region), parent, names and aliases (name, postal code, FIPS, ISO3, GBD location
  name). Its contract declares the key grammar once (`USA`, `US-<state FIPS>`, `US-<5-digit FIPS>`,
  `<parent>/<name>`, #247). `geo.py` reads it, and a test checks that every key `geo` can return exists there.
- **`dim_condition` holds every condition label and alias** a source uses, tied to its GBD cause and crosswalk
  concept, including clinical abbreviations (TB, HCV, MRSA). Aliases route questions only; they never change a
  number.
- **Synonyms and label crosswalks are declared in the contracts and translated in dbt.** Each source's contract
  maps its labels to the shared ontology terms, quoting the publisher's own label text, as `renamedLabels` already
  does for a label the publisher renamed. `make contracts` (`transform_gen.derived_columns`) generates the
  translation into the intermediate renamed-labels models, and dbt tests it: every label maps, and every target is
  an ontology term. The semantic models, the router and `resolve_terms` read only the translated terms from the
  dbt-built ontology. No synonym list lives in routing code.
- **Coverage is declared in each contract** as a typed `coverage` block (#223): kind, places with `valid_from` and
  `valid_to`, the denominator, and the publisher page that states it. It replaces `geographyBasis` prose and
  the untyped place keys `coverage.py` reads from `conformedDimensions` today. `registry.py` validates it and
  fails the load on a bad key. dbt builds it into `dim_dataset_coverage` (slowly changing, on the publisher's
  timeline) and `fct_dataset_place_year_coverage`, as #223 designs them.
- **The catalog's `geography` is derived**, not kept: `list_sources`, `search_datasets` and the catalog card read
  the levels of each source's declared places.
- **"United States" means the publisher's own national scope** (maintainer decision of 27 Nov 2026). Each source's
  coverage block names which of its rows is the national figure and what it includes, from the codebook.
  Nothing adds states up to make a national figure.
- **Territories are separate places.** Puerto Rico, Guam, the US Virgin Islands, American Samoa and the Northern
  Mariana Islands have level `territory`, never `state`.
- **The live-read coverage gate applies once,** where live reads start (`Engine._obtain`), not per tool (#248).

### What changes from today

| File | Change |
|---|---|
| `geo.py` | Reads `dim_place`; Puerto Rico becomes a territory |
| `registry.py` | `CatalogEntry.geography` is removed; `Contract.geography_basis` gives way to a typed `coverage` block |
| `catalog/*.yaml` | `geography` is dropped; condition labels and aliases move into the contracts' label mappings |
| `transform_gen.py` | Generates each source's label translation into its intermediate model, with its dbt tests |
| `contracts/*.odcs.yaml`, `contracts/models/` | Each source gains `coverage`; each conformed dimension and coverage model gets a contract |
| `transform/models/marts/` | The six conformed dimensions, `dim_dataset_coverage`, `fct_dataset_place_year_coverage` |
| `tools.py`, `analysis.py` | Read the coverage fact instead of `e.geography` |
| `coverage.py` | Reads the coverage fact through the seam its docstring plans |
| `query.py` | `Engine._obtain` takes the requested place keys and applies the coverage gate |

### Migration order

1. A typed `coverage` block in `registry.py`, optional at first, with key validation (#290, open).
2. `dim_place` and its contract (#290), and the test that every `geo` key exists in it. `geo.py` reads it.
3. Territories become their own level. This changes what some answers call Puerto Rico, so the pull request
   lists every answer that changes.
4. Label mappings in the contracts, generated into the intermediate models with their tests (#416 starts with
   NNDSS); then
   `dim_condition`, `dim_measure`, `dim_population_group` and `dim_source`, with the crosswalk export.
5. Coverage blocks per source, each citing its publisher page. A place not stated there is `unknown` and an open
   question (hard rule 1).
6. The coverage models (#223), and the readers move onto them. The live gate moves into `Engine._obtain` (#248).
7. `validate` warns on a catalog `geography` field for one release, then refuses it.

### What it closes or supersedes

- Closes #223, and meets the acceptance checks of #247 and #248, which were closed into #337 and #341.
- Supersedes the coverage inference merged in #185 (`declared_coverage` reading `conformedDimensions` from
  `contract.raw`).

### Open questions for the maintainer

1. Where do the place names and aliases Census doesn't list come from: one control-plane export a maintainer
   reviews, or a catalogued reference source per place family (WHO countries, cities reported apart, #266)?
2. NNDSS publishes both `TOTAL` and `US RESIDENTS`. Which is its national figure? The codebook should say; until
   it does, that stays an open question in the contract.
3. Which code systems beyond GBD names and the crosswalk join the ontology first (ICD-10-CM, LOINC), given their
   licences?

## Decision 4. A router that knows each layer's question kinds

### The decision

- **Each layer's semantic model declares the question kinds it answers.** The kinds are: counts, rates, trends,
  comparisons, signals, coverage, provenance, exploration and literature hand-off. Each series and metric also
  declares, in an `answers` block, the conditions and measures it serves, as `dim_condition` and `dim_measure`
  keys. Places and years come from the coverage fact (decision 3), not from a second list. Some series should
  answer only when asked for by name, such as vaccination coverage. Such a series declares that kind in its
  `answers` block, which replaces `asked_with` (#244).
- **The client structures the question.** `suggest_datasets` and `get_series` take a question kind, a condition,
  a measure, places and years, which Claude fills from the clinician's words. A free-text `question` is still
  accepted, matched only against declared vocabulary (`dim_condition` and `dim_place` names and aliases, the
  declared kinds), and the answer says how it was read.
- **One router classifies and sends.** It resolves the terms through the ontology, finds the models whose
  semantic model declares that kind for that condition and measure, checks the coverage fact for the places and
  years, and picks the highest layer that fits: data products, marts, silver, then raw. A literature question
  goes to the literature hand-off (`find_prior_work`, and the PubMed connector).
- **It falls back instead of refusing** (decision 0). When nothing fits exactly, it widens one term at a time,
  only through the ontology (crosswalk parents, pathogen and syndrome, place containment) and the coverage fact:
  the nearest condition held, the containing or nearest covered place, the years held, an unsplit group, the
  counts without a rate. It never widens on a spelling match: `did_you_mean` stays a labelled spelling aid. It
  answers from the highest layer that holds the widened question, says what was widened and why, and suggests the
  next question.
- **A missing grain is named as a grain:** "NNDSS reports by state and year; the nearest held is Michigan,
  2023", from `dim_place`'s levels and the coverage fact, never as a misspelt name. A hospital or facility is not
  a place any coverage declaration holds, and `dim_place` has no facility level: the answer says so and offers
  the containing county or state. Whether to serve published facility-level data at all is a new policy for the
  maintainer (open question 5), not something hard rule 4 settles.
- **An ambiguous term gets options, a stated default, and a question first.** For "STDs", "hepatitis" or "flu"
  the router returns the options and its default. Where the client supports elicitation (form mode, an enum, and
  never patient information), it asks before choosing. Otherwise it answers every option side by side, each
  labelled, and says which one a single figure would use.
- **"No data held" is for nothing held,** as decision 0 defines it. That reply lists what is held for the
  condition, the place and the time separately, then ends with the routes onward: the exact IHME GBD connector
  call where the crosswalk names a cause (or the pathogen route, such as
  `get_etiology(pathogen_name='Legionella spp')`), PubMed for the literature, and `propose_source` for a public
  primary source the clinician names (decision 5).
- **One typed fallback envelope on every answer.** Each result carries `asked`, `answered_as`, `widened` (a list,
  each with its reason), `why` and `next_question`, beside the layer, model, build id, checks and qualifications
  (decision 1). It goes in the MCP result's `structuredContent` with a declared `outputSchema`, and is mirrored in
  the CSV and text heading. When `answered_as` differs from `asked`, that content block is marked
  `audience: ["user", "assistant"]`, so the client shows it and the model reads it too, and the text the model
  reads states the qualification as well.
- **`isError` follows the MCP specification.** A decline the model can fix (a bad or missing argument, a label
  that does not exist) is `isError: true`, with the fix. A qualified fallback answer and "no data held" are
  answers, `isError: false`. System refusals stay `isError: true` with their next step.
- **A `resolve_terms` tool** reads the dbt-built ontology (`dim_condition`, `dim_place`, `dim_measure`), the same
  translated terms the router reads. For the words given
  it returns every candidate across conditions, pathogens, places and measures, with its type, level, how it
  matched (alias, crosswalk, abbreviation), its coverage, and the exact next call. "Legionnaires disease" finds the
  condition label and the pathogen; "Valley fever" finds coccidioidomycosis. The client can confirm a reading
  before it asks for numbers.
- **Annotations are honest.** Tools that can read a live source (WHO GHO) or fetch at question time carry
  `openWorldHint: true`; every tool keeps `readOnlyHint: true`.
- **The string heuristics go:** `_STOP`, `STOP_WORDS`, `_GEO_WORDS` and `_haystack` in routing, `catalogued_labels`'
  word matching, `coverage.ABBREVIATIONS` and `coverage.GENERIC_WORDS` (with the parts of `routing_vocabulary.yaml`
  that only they read), `tools._unplaced` and `Series.asked_with`.
  `search_datasets` may still rank by words, since it searches rather than decides fit.

### Evidence: the MCP routing study

An MCP routing study, run by an agent session on 28 Nov 2026 while this record was drafted, probed the IHME GBD
connector 27 times and read the
[MCP 2025-11-25 tools specification](https://modelcontextprotocol.io/specification/2025-11-25/server/tools),
its [elicitation](https://modelcontextprotocol.io/specification/2025-11-25/client/elicitation) section and
Anthropic's [tool-design guidance](https://www.anthropic.com/engineering/writing-tools-for-agents). The bullets
above adopt its top recommendations. No issue, pull request or file holds the study, and its probe transcripts
were not kept, so this section is its record: the findings below are all of the evidence this decision cites
from it, and each can be checked again by repeating the probe it names against the connector and the
specification. What it found:

- GBD's `lookup_term` resolves every kind of term with an exact next call, and its `vague_term` block gives
  options, a default and "ask the user; do not choose for them". These are the patterns behind `resolve_terms`
  and the ambiguity rule.
- Spelling matches mislead: "Valley fever" suggested Yellow fever, and "Lyme disease" suggested NCDs. So the
  router never widens on spelling.
- Grain gaps looked like misspellings: a county or a hospital came back as "did you mean Michigan?". So the
  router names a missing grain.
- GBD's best "no" lists what it does model for the entity asked about. That is the pattern for "what is held".
- The specification asks for `isError: true` on errors the model can correct, and gives `structuredContent` with
  an `outputSchema` for typed results. Our server marks no result as an error, and `openWorldHint` is false even
  on live-read tools.

### Today's refusals, and who answers instead

Read from `tools.py`, `query.py`, `sql_guard.py`, `analysis.py` and `hub.py` on main. "Fact" and "silver" mean
the source's mart fact and its staging or intermediate model.

| Today's refusal (where) | What the router does instead | Layer |
|---|---|---|
| `unknown_condition` (`tools.unknown_condition`) | Resolves the words through `dim_condition` aliases and the crosswalk. If a related label is held (today's `nearest_served`), answers with its rows, qualified "These are \<held condition\> figures, the nearest we hold; we hold none for \<asked condition\>." Only if nothing is held: "no data held", what is held nearby, and the GBD hand-off | Fact, else silver |
| `no_dataset_matched` (`search_datasets`) | Lists the sources nearest by condition, place or time, each with what it lacks | Ontology and coverage fact |
| `place_not_covered` (`get_series`) | Answers for the nearest covered place (the containing state, the nation, the catchment), qualified with its coverage status | Fact |
| Coverage "unknown" fits (`suggest_datasets`) | Answers with the rows held, qualified "The publisher doesn't say which places this covers; these are the places in its rows." | Fact, else silver |
| `source_has_no_series` (`get_series`) | Reads the source's rows directly | Silver |
| `filter_matched_nothing` (`tools.matched_nothing`) | Shows the values held for that dimension, and the rows for the nearest ones | Fact, else silver |
| `no_breakdown`, `no_place_breakdown` (`get_series`) | Answers without the split, and names the sources that have it (`dim_population_group`, coverage fact) | Fact |
| `ambiguous_condition` (`analysis.py`) | Returns the options and a stated default, and asks first where the client supports elicitation; otherwise answers each option side by side, each labelled | Fact or product |
| `no_denominator`, `no_rate` (`analysis.py`) | Returns the counts, and any rate the publisher gives; says no matching population is held | Fact |
| `no_trend`, `too_few_points` (`analysis.py`) | Returns the years held as rows, and says how many more a trend needs | Fact |
| `no_weekly_series`, `no_signal`, `incomplete_history`, `week_out_of_range` (`analysis.py`) | Returns the weeks or years held, and says what the signal method needs | Fact, else silver |
| `no_age_groups`, `age_groups_mismatch`, `suppressed_age_group` (`analysis.py`) | Returns the crude rate and the age rows held, flagged | Fact |
| `no_rows` (`analysis.py`) | Reads the request's rows at the next layer down | Silver, else raw |
| `unknown_column`, `empty_filter`, `no_time_dimension` (`query.compile_metric`) | Answers from the model that has the column, or from raw where silver lacks the field | Silver, else raw |
| `weekly_sum`, `non_additive`, `would_combine_rates`, `needs_single_value`, `empty_in_sum`, `not_incidence`, `not_a_human_count` (`query.py`, `sql_guard.py`, `analysis.py`) | The figure, qualified, with the figure without the problem beside it (ADR 0018, #226) | Same layer |
| `index_not_built` (`find_prior_work`) | Returns the abstract sources held, and hands off to PubMed | Silver (private tier) |
| `served_as_other_measure` (`tools.py`) | Answers with the figures in the measure the publisher gives, qualified with what that measure is and how it differs from the one asked | Fact |
| `modelled_measure` (`tools.py`) | Not data we hold: the GBD hand-off with its exact connector call (ADR 0004), beside any observed counts held for the same condition and place | Fact |
| `unknown_dimension`, `unknown_metric` (`query.py`) | Answers with the nearest dimension or metric the model declares, qualified, and lists the ones it has | Fact, else silver |
| `needs_grouping`, `needs_period` (`query.py`) | Answers grouped by the period the metric needs, and says why the grouping asked for can't apply | Same layer |
| `nothing_to_compare`, `bad_fit_on`, `unknown_dataset`, `unknown_table`, `question_too_long` | Not missing data: asks for the one missing or wrong argument, and suggests one | None |

These stay refusals, because they are about the system, not the data: `quality_not_run` (only a check that never
ran blocks, ADR 0018), `publisher_unreachable`, `publisher_bad_table`, `no_snapshot`, `too_slow`, `busy`,
`too_large`, `too_much_memory`, `too_many_rows` and the paging codes (`bad_page`, `no_such_page`, `bad_pin`,
`page_data_changed`, `page_rows_changed`). Each already gives a next step.

Two refusals are about what the hosted server may serve, and also stay: `not_on_hub` (`hub.py`) and `not_live`
(`hub.py`, `golive.py`; hard rule 17). The router never widens past them: a fallback never reaches a dataset the
hosted server does not serve, or one whose exact contract text has not passed the go-live gate. It may widen to
another dataset that does.

### The measure of success

- **The "no data held" share,** as decision 0 defines it, with that one denominator: questions labelled as
  having data held. It should fall release over release.
- **Where it is tracked:** the behaviour evaluation (`eval/report.py`) adds it to its per-class and overall
  tables for DEV and, as aggregates only, TEST, wherever a question carries the data-held label (open
  question 4). The `DECLINE_NEAREST` class already expects the nearest data. The sealed numeric set
  (`evaluation.score`, `make eval`) has no such label and its labels are frozen (hard rule 14), so it does not
  report this share; it keeps its own `right_among_answerable` and may add the declined share among answerable
  questions under that name, never as this measure. The go-live gate (hard rule 17) already requires every
  question in a dataset's three sets to be answered; this measure covers the questions no one dataset owns.
- **Correctness still gates:** the release bar stays at most 2% wrong among answered and at least 80% right among
  answerable. A fallback answer that presents the nearest data as the data asked for counts as wrong.
  The typed `answered_as` field lets the scorer check that automatically.
- **The sealed scorer changes first.** On main, `evaluation.outcome` scores any answer to a question the data
  can't answer as wrong (`if not q.answerable: return "wrong"`). Under that rule every qualified fallback to an
  unanswerable sealed question would count as wrong and fail the release bar. So a pull request of its own,
  before migration step 5, changes the outcome rule: a fallback whose `answered_as` differs from `asked` and says
  so scores as declined for the question asked, and one that presents itself as the question asked scores as
  wrong. That change follows from this design, never from a held-out result (hard rule 14), and its pull request
  says so.
- **New DEV questions** follow the routing study's probes (Valley fever, flesh-eating bacteria, Legionnaires
  disease, *C. auris*, a county, a hospital, a week, "STDs"), each labelled with the nearest held data and the
  right hand-off. They are written for DEV and never drawn from `eval/sealed/` (hard rule 14).

### What changes from today

| File | Change |
|---|---|
| `registry.py` | Question kinds per semantic model; `Series.answers` and `Metric.answers`, validated against the ontology |
| `semantic/*.yaml` | Declared kinds per layer; an `answers` block per series and metric |
| `tools.py` | `suggest_datasets` and `get_series` (`series_for`, `catalogued_labels`, `_match_places`) call the router; the word lists go |
| `server.py`, `helpers.py` | Tool text names the structured arguments and how a fallback answer reads; each tool declares its `outputSchema`; results set `structuredContent` and `isError` as above; live-read tools get `openWorldHint: true` (today `READ_ONLY` sets it false on every tool); `make docs` regenerates the docs |
| `tools.py`, `server.py` | A `resolve_terms` tool over the ontology |
| `tools.py`, `analysis.py`, `query.py` | The refusals above become fallback answers, each with what was widened and a next question |
| `eval/report.py`, `evaluation.py` | The "no data held" share beside correctness |
| `evaluation.py` (`outcome`) | A qualified fallback scores as declined for the question asked, in its own pull request before step 5 |

### Migration order

1. Declared kinds and `answers` blocks, drafted by inference and reviewed by a maintainer (hard rule 3), with
   validation. No routing change.
2. The router, plus a test that it gives the same fit or no-fit verdicts as today's routing on the existing
   routing tests and the `make smoke` journey. Any verdict that changes is listed in the pull request.
3. `suggest_datasets` and `get_series` switch to the router; the structured arguments are added. The typed
   envelope, `isError` and `openWorldHint` land with it, and `resolve_terms` after `dim_condition` (decision 3,
   step 4).
4. The "no data held" share is added to the evaluation reports, measured once on today's server as the baseline.
5. The refusals in the table become fallback answers, one tool per pull request, each showing the DEV share
   before and after.
6. The word lists and heuristics are deleted, `asked_with` (from #244) among them. Open pull requests that add
   `asked_with` (#180, #246) declare kinds and `answers` instead.

### What it closes or supersedes

- Supersedes the routing parts merged in #185 (abbreviations, generic words, `_unplaced`) and `asked_with` from
  #244 and the coverage source pull requests.
- Closes #247's request to pin semantic-label routing words: routing words are declared, so renaming a label no
  longer changes routing.

### Open questions for the maintainer

1. Should `suggest_datasets` keep free text at all, or take only structured arguments?
2. Is the list of question kinds complete, and does each analysis tool (`get_rate`, `compare_rates`,
   `get_trend`, `age_adjust`, `check_signal`) map to exactly one kind?
3. How far may a fallback widen before it stops being useful: one term (place, or condition, or years), or
   several at once?
4. The "no data held" share needs to know which questions have data held. Is that a new label on DEV only, since
   TEST's labels are frozen (hard rule 14), with TEST measured through its existing classes?
5. Should the server serve published facility-level data (such as hospital HAI rates), as a place level of its
   own? Today no coverage declaration holds a facility and `dim_place` has no facility level; hard rule 4 bars
   re-identifying people, not publishing facilities.

## Decision 5. Demand-driven ingestion

Issue [#285](https://github.com/jtouley/health-data-registry/issues/285). A clinician's session will find public
sources we don't hold. An agent session pulls each one in, reviews it, and drafts its pull request, and the
router answers from the fallback meanwhile.

### The decision

- **`propose_source` records source metadata only.** The client calls it with the dataset's URL or landing page,
  the topic, the places and the years. Those are its only arguments, and none is free text: the URL must be
  `https` with a host and path only (no user, port, query string or fragment, which are refused, not stripped);
  the publisher is read from the URL's host; the topic is a `dim_condition` key, or `denominator` or `covariate`;
  places are `dim_place` keys and years are integers. A source whose condition the ontology doesn't hold yet is
  proposed with the URL alone. It never records the clinician's question or any conversation text (hard rule 4;
  no logging of questions). The hosted server rate-limits it per
  session and overall, as `hosted.py` does for every tool.
- **An append-only request log in the ops control plane.** Each request is a series of events: `proposed`,
  `triaged`, `accepted` or `rejected` (with a plain reason), `connected`, `drafted`, `ingested`. Events are never
  rewritten, the same pattern as #277. A repeat proposal adds weight to the open request, never a duplicate.
- **Hosted and local proposals count the same** (maintainer, 28 Nov 2026).
- **An agent session picks it up at once, never the hosted server.** The server only appends `proposed` and
  raises a wake signal; it never fetches or builds. A proposal relevant to infectious disease or to our base
  statistics (denominators and covariates) is picked up straight away, with no demand threshold (maintainer,
  28 Nov 2026). Scheduled tasks run at most hourly, so "at once" needs an event path: the ops log writer sends a
  wake event (a GitHub `repository_dispatch`, or a watched URL) that starts an agent session. An hourly scheduled
  drain stays as the fallback for any wake that was lost. The agent session, in its own sandbox, does the rest:
  1. **Triage**, before any fetch, against the hard rules: rule 2 (ADR 0018: rows, flags and uncertainty ranges
     can be kept as sent), rule 3 (contracts stay drafts until reviewed), rule 4 (no
     record-level data that could re-identify anyone), rule 6 (a primary publisher, ADR 0002, over HTTPS), rule
     10 (the licence decides mirroring) and rule 11 (infectious disease, a denominator, or a covariate under
     ADR 0019). A rejection is an event with its reason.
  2. **Pull in and profile.** It fetches the dataset from the publisher, profiles fields, grain, coverage, codes,
     suppression, flags and row counts, and reads the codebook. Nothing it fetches is committed (hard rule 5).
  3. **Connect.** It opens a source issue or draft pull request that records which conformed dimensions the
     source maps to (`dim_place`, time, condition through the ontology and GBD names, measure, population
     group), where it overlaps or conflicts with sources we hold, which router question kinds it could answer,
     and open questions for anything the codebook doesn't state (hard rule 1).
  4. **Extend through the factory** (ADR 0016; config where an adapter type fits) and draft the pull request:
     the catalog entry with its host catalogued; ODCS contracts at every layer, with raw integrity, silver
     rules and fill rates, and mart product tests; the ODPS port; the semantic model with its question kinds;
     the generated dbt models, plus a mart where a data product needs one; data quality checks from the contract
     (#240), dbt unit tests, synthetic fixtures, offline tests and a live `network` test.
- **Drafts wait for an active orchestration session.** An agent-drafted pull request stays in draft until an
  active orchestration session, the current one or any later one, reviews it and starts the review round
  (maintainer, 28 Nov 2026). Nothing self-merges.
- **The pull request lands like any other.** "How changes land" in CLAUDE.md applies: the pull request's own CI
  is the gate, then one review round by fresh agents and one fix round by the builder. The contracts stay drafts
  until reviewed: a maintainer's review, or for going live, the go-live gate's passing runs (hard rules 3 and
  17). Merging adds `ingested`, and the router can use the source from the next build.
- **The router answers from the fallback meanwhile** (decision 0), and says the source has been proposed and is
  being reviewed.
- **Nothing is fetched at question time from an uncatalogued host.** `fetch.py`'s catalogued-host rule is
  unchanged: a proposed URL is data in the log, never a fetch target for the server.
- **Visible.** `list_sources` shows each open request, its state and a link to its issue or draft pull request.

### What changes from today

| File | Change |
|---|---|
| `tools.py`, `server.py` | A `propose_source` tool; `list_sources` shows open requests |
| `hosted.py` | Rate limits for `propose_source`; its arguments stay out of every log |
| New ops module (beside `release_gate.py`) | The append-only request log: append events, read state, merge repeats |
| The ops log writer | Sends the wake event after each `proposed` append |
| An event-started agent session, an hourly scheduled drain, and a repo skill for both | Triage, profile, connect, draft the pull request |
| `helpers.py` | A helper step for "this source isn't held yet: propose it" |

### Migration order

1. The log's event format, with its ODCS contract as a control-plane export, and its tests.
2. `propose_source` on stdio, appending to the local lake's ops log.
3. The hosted server appends to the private ops log (open questions 1 and 3).
4. The router names open requests in its fallback answers.
5. The agent session, started by the hourly drain: triage and the connect issue first, then the drafted pull
   request.
6. The wake event, so a relevant proposal is picked up at once (open questions 2 and 3); the hourly drain stays.

### What it closes or supersedes

- Implements #285.

### Open questions for the maintainer

1. The server is read-only today (its only state is the in-memory counters, #486). Is an append-only write to the
   request log, plus the wake event, and nothing else, acceptable for the hosted server?
2. Which wake path: a `repository_dispatch` (the writer then holds a token scoped to that one event) or a watched
   URL with no repository token?
3. The wake event and the hosted server's appends to the private ops log both send proposal metadata off the
   server. Hard rule 6 says "no telemetry" means nothing is sent off the server, with only content-free counters
   allowed (the maintainer's decision of 9 Dec 2026). So the hosted part of this decision (migration steps 3 and 6)
   needs the maintainer to amend hard rule 6 first. Is a proposal's metadata, with none of the question, an
   exception the maintainer will make, or does `propose_source` stay on stdio only?

## Consequences

- Every number a clinician sees comes from a tested model of one gate-passed build. Its envelope names the layer,
  the checks and the qualifications, and the reply says what they mean in plain words (decision 1).
- A source a clinician needs and we don't hold is queued, and an agent session drafts its pull request through
  the factory; the server never fetches it ad hoc.
- The facts hold all the data; the data products stay curated and grow with usage.
- Adding a source adds declarations (contract rules, coverage, ontology terms, question kinds), not code or word
  lists.
- Python's own staging and checking paths are retired in favour of dbt and its compiled SQL. That settles
  ADR 0017's "one staging path".
- Implementation is a series of pull requests. This record changes no code, and
  [docs/architecture.md](../architecture.md) describes today's behaviour until they land.
- `docs/architecture.md`'s module map changes with the implementing pull requests: `query.py`, `quality.py`, `geo.py`,
  `tools.py` and the marts line ("dims, one fact per source").
