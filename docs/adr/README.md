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
| [0016](0016-crawler-factory.md) | Crawler factory: a closed set of generic adapter types, per-source config in the catalog, named pure extensions, one shared fetch core ([audit](../dev/crawler-audit.md)) | Accepted |
| [0017](0017-immutable-raw-reproducible-builds.md) | Immutable raw, reproducible builds: one raw writer, a build manifest pinning every input, outputs keyed by build id, determinism rules, a rebuild-from-raw test, and data-quality gates on `LATEST` and publishing | Proposed |
| [0018](0018-show-everything-qualify-dont-decide.md) | Show everything; qualify, don't decide: every row the publisher sent comes back with its flag; any figure is computed when asked and qualified, citing the qualification's source, with the figure without the problem beside it where there is one; gaps are data; only a data check that never ran blocks. Replaces hard rule 2 | Accepted |
| [0020](0020-contracted-layers-ontology-router.md) | Answer with what we hold: fall back layer by layer and say "no answer" only when no catalogued data touches the question. Contracted layers, one ontology, one quality engine and a router: every answer reads one gate-passed build and names its layer (raw, silver, marts, data products) and its checks; facts span every row and attribute, and data products are curated views that grow with usage; every layer's checks come from one contract-bound factory, and only a check that never ran blocks; one ontology and conformed dimensions, `dim_place` with declared coverage, are the only place keys; a router sends each question to the layer whose semantic model declares its kind, falling back from data products to facts, silver and raw; sources a session finds that we don't hold are proposed as metadata only into an append-only log that an agent session drains: it triages, profiles, connects and drafts the source pull request through the factory; the server never fetches them ad hoc. First step built: sources are read from their gate-passed marts | Proposed |
| [0019](0019-covariates-for-infectious-disease-rates.md) | Hard rule 11 widens to covariates that explain infectious-disease rates (e.g. SVI): area-level only, beside an infectious-disease answer and never a topic of their own, never a denominator, no new fields of medicine | Accepted |

The spec's current positioning (three layers: crawler and lake, an open health data hub on Hugging Face, and the MCP
server with analysis tools; datasets hosted on the hub wherever the licence allows; restricted sources "listed, not
hosted" and fetched by the server at run time) changes where restricted sources are fetched in 0001 and how the
server is reached in 0011. Those records still describe what ships today; a superseding record is pending.
