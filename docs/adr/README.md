# Architecture decision records

Each file records one decision: its status, context, the decision and its consequences, with the spec section it
comes from. A new decision gets the next number. A changed decision gets a new record that supersedes the old one;
records are not rewritten.

| ADR | Decision | Status |
|---|---|---|
| [0001](0001-crawl-outside-claude.md) | The crawl runs on a schedule, outside the chat; the server reads only snapshots, and restricted sources are fetched onto the user's machine | Accepted |
| [0002](0002-primary-sources-only.md) | Primary sources only | Accepted |
| [0003](0003-provenance-on-every-result.md) | Provenance on every result: source URL, `retrieved_at`, sha256, dataset version | Accepted |
| [0004](0004-aligned-data-no-gbd-verdicts.md) | Return GBD-aligned data; never a GBD-vs-local verdict; never call or mirror GBD | Accepted |
| [0005](0005-raw-fetches-hash-addressed.md) | Raw fetches are kept, hash-addressed | Accepted |
| [0006](0006-no-llm-extraction.md) | No LLM extraction into stored data | Accepted |
| [0007](0007-odcs-contracts-and-semantic-models.md) | ODCS v3.2.0 contracts and dbt-style semantic models; the contract facts rule | Accepted; its aggregation rule superseded by 0018 |
| [0008](0008-governed-sql-and-metrics.md) | Named tools over reviewed metrics, with governed read-only SQL as the escape hatch | Accepted |
| [0009](0009-licences-decide-mirroring.md) | Licences decide what is mirrored | Accepted |
| [0010](0010-apache-2-licence.md) | Apache-2.0 licence for the code | Proposed |
| [0011](0011-local-stdio-first.md) | Local stdio server first; hosted Hugging Face Space later | Proposed |
| [0012](0012-built-for-clinicians.md) | Built for clinicians: helpers as MCP prompts, with copy-paste docs | Accepted |
| [0013](0013-browser-fetcher-on-government-hosts.md) | The browser fetcher may read government hosts: honest user agent, 10 s pace, no evasion; a challenge, CAPTCHA, 401, 403 or 429 stops the crawl | Accepted; superseded in part by [0016](0016-crawler-factory.md) (robots.txt on government hosts) |
| [0014](0014-bibliographic-registries-as-primary-routes.md) | Bibliographic registries (Crossref, OpenAlex, Europe PMC) are primary-source routes for DOI records, not aggregators | Accepted |
| [0015](0015-elt-raw-data-stored-as-sent.md) | ELT, not ETL: raw data is stored as the publisher sent it; values change only in staging and the dbt models; the raw source contract is loose; a change to the raw layer is a new contract version and a new snapshot, never a rewrite | Proposed |
| [0016](0016-crawler-factory.md) | Crawler factory: a closed set of generic adapter types, per-source config in the catalog, named pure extensions, one shared fetch core ([audit](../dev/crawler-audit.md)) | Accepted; superseded in part by [0021](0021-declared-post-requests.md) (declared POST requests on `https_file`) |
| [0017](0017-immutable-raw-reproducible-builds.md) | Immutable raw, reproducible builds: one raw writer, a build manifest pinning every input, outputs keyed by build id, determinism rules, a rebuild-from-raw test, and data-quality gates on `LATEST` and publishing | Proposed |
| [0018](0018-show-everything-qualify-dont-decide.md) | Show everything; qualify, don't decide: every row the publisher sent comes back with its flag; any figure is computed when asked and qualified, citing the qualification's source, with the figure without the problem beside it where there is one; gaps are data; only a data check that never ran blocks. Replaces hard rule 2 | Accepted |
| [0019](0019-covariates-for-infectious-disease-rates.md) | Hard rule 11 widens to covariates that explain infectious-disease rates (e.g. SVI): area-level only, beside an infectious-disease answer and never a topic of their own, never a denominator, no new fields of medicine | Accepted |
| [0020](0020-contracted-layers-ontology-router.md) | Answer with what we hold: fall back layer by layer instead of refusing; one gate-passed build read through contracted layers, one quality engine, one ontology with conformed dimensions, a router, and demand-driven ingestion of sources we don't hold | Proposed |
| [0021](0021-declared-post-requests.md) | Declared POST requests: a publisher's read endpoint that serves its data only to a POST may be declared on `https_file` as a fixed, bounded body in the catalog, sent through the shared fetch core with no redirects and no added headers, and recorded in provenance by method and body sha256 | Accepted |
| [0022](0022-data-currency-declared-observed-derived.md) | Data currency: each contract declares the publisher's cadence, usual lag, first period, finality and cutoffs (ODCS `slaProperties` and `customProperties[currency]`, each cited or an open question); each load and build records the period it holds and the publisher's own "updated" time in its manifest; overdue is derived against a control-plane grace; `describe_dataset`, `get_provenance` and answers to questions about how current the data is give it in plain words; other answers don't volunteer it (narrowing hard rule 2 for those statements, the maintainer's decision), and keep the publisher's own provisional marks on rows | Accepted |
| [0023](0023-atlasplus-declared-post.md) | AtlasPlus: amends 0021 and 0016 so `dashboard_export` flavour `atlasplus` may declare a POST, whose body may hold a comma-joined list of integer ids built at catalog load (at most 256 ids, 2,048 characters, 32 bodies); a source with a declared request may set its own read timeout in the catalog, between the existing `READ_TIMEOUT_S` and `FETCH_TIMEOUT_S`; labels come from CDC's codebook, fetched before and after the data; state level only | Accepted |
| [0024](0024-go-live-checks-qualify-not-block.md) | The go-live checks qualify an answer and no longer block a dataset: every licence-allowed (`hosting: public`) dataset is in the hub release and served by the hosted server; an answer from one whose contract text hasn't passed carries one short note. Amends hard rule 17 | Accepted |
| [0026](0026-metadata-changes-need-no-decision.md) | Metadata-only contract changes need no owner decision: a release built with an earlier text is read when every changed path is metadata, computed at load from the earlier text kept in `contracts/_history`, and failing closed on anything else | Accepted |
| [0027](0027-every-source-served-off-switch-per-source.md) | Every source is served, restricted ones included: contracts, data checks, marts and the dbt build decide quality, the question sets are acceptance tests, and `HDR_SOURCES_OFF` switches a source off by name. Amends ADR 0024 and hard rule 17 | Accepted |
| [0025](0025-dataset-discovery.md) | Dataset discovery: a weekly job lists the public datasets of the portals in its private settings through each portal's own catalog API on the publisher's host, marks the ones already loaded, and asks an automated screen about each new or changed one; the answers are a suggestion for a reviewer, never a fact (hard rule 9); currency comes from the publisher's own date; possibly person-level datasets are listed by name and columns only (fail closed, and by the publisher's own wording, hard rule 4); the screen's host is the one exception to hard rule 6, reached only by the job through the fetch core; nothing is loaded | Proposed |
| [0028](0028-surfaces-are-thin-adapters.md) | The MCP server, the hosted HTTP API and the CLI are thin adapters over one core (registry, query, tools): no surface holds its own query, aggregation, refusal or provenance logic, checked by tests/test_surfaces.py. Hard rule 18 | Accepted |
| [0029](0029-ingestion-gets-the-data-in.md) | Ingestion saves and lists every response before anything reads it; parsing and staging keep and flag what they can't use; raw travels only through private storage | Proposed |

The spec's current positioning (three layers: crawler and lake, an open health data hub on Hugging Face, and the MCP
server with analysis tools; datasets hosted on the hub wherever the licence allows; restricted sources "listed, not
hosted" and fetched by the server at run time) changes where restricted sources are fetched in 0001 and how the
server is reached in 0011. Those records still describe what ships today; a superseding record is pending.
