---
name: add-source
description: Add one publisher dataset to health-data-registry, from its link to a pull request ready for review, config only. Use as `/add-source <link>`, or whenever a task says to add, load or ingest a new source or dataset.
---

# Add a source

From a publisher's link to a PR with a green "CI result", in config, contracts and synthetic test data. CLAUDE.md's
hard rules and "How changes land" hold throughout. This skill is the order of work; the facts live in the linked
docs.

**Stop and ask** whoever gave you the task (don't work around it) when: the table has one row per person; you
can find no licence statement at all, or the scope is unclear; no adapter type can read it; or it needs Python in `src/`. A question only a publisher
or maintainer can answer is not a reason to stop: it becomes an open question in the contract.

## The one path: load, then transform

[ADR 0015](../../../docs/adr/0015-elt-raw-data-stored-as-sent.md) and
[ADR 0029](../../../docs/adr/0029-ingestion-gets-the-data-in.md) (hard rule 15):

`ingest` saves what the publisher sent → raw records → generated staging (types, casts, key checks, flags) →
intermediate (business rules) → marts (what answers read).

There is no other route. No ingestion code for one source, no value changed on load, no hand-written staging.

**The load step does not yet keep every value as sent**
([#104](https://github.com/jtouley/health-data-registry/issues/104)). Don't tell anyone a source is stored as sent
without looking. Today:

| Type | Changed before staging |
|---|---|
| every type | each value is written as text (`store.py`, raw records) |
| `socrata` | undeclared columns are not fetched unless `socrata: {select: all}` (**set it for a new source**); nested objects re-serialized |
| `https_csv` | columns the contract doesn't read are dropped, unless the source has a staging extension |
| `https_file` | header labels trimmed; header rows joined, footers dropped, section headings filled down |
| `html_table` | whitespace collapsed; a page that isn't UTF-8 is corrupted |
| `pdf_table` | cell text rebuilt from page geometry (spacing, joins, filled groups) |
| `tableau` | suppressed values such as `<6` emptied and flagged; undeclared fields dropped |
| `odata` | nested fields dropped; numbers re-written (1.50 → 1.5) |

**What you write by hand:** the catalog entry (step 3), the contract with its context block (steps 4 and 5), the
semantic model (step 6), corrections to the fixture rows `make source` drafts, a test that each `sql` rule can fail,
and a changelog note (step 8). `make source ID=<id>` (step 9) generates the rest, the mart included, and checks it.

Set up once: a branch from main, `make install`, `make hooks`. In a shallow clone, `git fetch --unshallow` first, or
the contract-version check fails on history it can't see.

## 0. Is there a draft?

The link finder ([automation.md](../../../docs/dev/automation.md#link-finder)) may already have tried the link. In
the private dataset `health-data-registry-ops-source-index`, `links/latest/trials.csv` names each tried address, its
draft id and whether it was read as person-level, and `links/drafts/<draft id>/` holds a draft catalog entry,
contract and semantic model. Start from the draft when there is one: copy the three files, give the source a proper
id, and go through every step below. Nothing in it is reviewed; its open questions and placeholders are yours to
answer from the publisher's pages. Don't paste anything from the private dataset into a public place before the
source is catalogued.

## 1. Worth adding, and allowed?

- **Not already here.** `grep -ril "<dataset id>\|<title words>" catalog/ contracts/*.odcs.yaml`. A table that
  repeats rows another source holds is not loaded again; say which columns are really new.
- **In scope** (hard rule 11): infectious disease, its denominators, its covariates, or a place-code list.
- **Primary source** (hard rule 6): the agency's own page or API, never a news or aggregator copy.
- **One row per person?** Ask before going on (hard rule 4).
- **Licence** (hard rule 10, [licenses/README.md](../../../licenses/README.md),
  [ADR 0027](../../../docs/adr/0027-every-source-served-off-switch-per-source.md)). Read the publisher's own
  statement; check the description for rows under other terms. A statement that doesn't clearly allow redistribution
  means `hosting: private`.

| Terms | Catalog | What happens |
|---|---|---|
| Redistribution allowed (most US federal) | `hosting: public` | Weekly refresh publishes it |
| Forbidden or unclear | `hosting: private`, no `private_store` | Saved tables kept privately, else read live; raw never stored |
| Forbidden, and too slow or fragile to read live | `private_store: records` | Kept in the source's own private store ([Private stores](#private-stores)) |

## 2. Look at the real source

Fetch into your scratchpad, never into the repo. Write down, with the URL and date you read each:

- every field, its type and the publisher's description; the codebook page;
- the grain: what one row is. Group by your proposed key and check no group holds two rows;
- history (first and last period), row count, how often it updates;
- **the profile of the real data**, which step 5 turns into rules and the PR reports:
  - rows by year and place, and gaps in either;
  - keys that hold more than one row;
  - blanks per column;
  - every code and label present, against the codebook (suppression codes and footnotes too);
  - minimum and maximum of each figure; totals against their parts;
- anything that would mislead: inclusion thresholds, a column name that contradicts the title, provisional periods.

For Socrata: `https://<host>/api/views/<id>.json` (fields, licence) and `/resource/<id>.json?$select=...&$group=...`.
If the network refuses the host, say so; never write a source from a description of it.

Pick the adapter type ([ADR 0016](../../../docs/adr/0016-crawler-factory.md); config models in
`src/health_data_registry/source_config.py`). Copy the named entry, its contract and semantic model.

| Type | Use when the data is | Copy |
|---|---|---|
| `socrata` | a data.cdc.gov or other Socrata table (`/resource/<id>.json`) | `cdc_beam_report` |
| `https_csv` | one CSV file at a fixed address | `census_county_pop` |
| `https_file` | a CSV, xlsx, zip member or JSON arrays | `cdc_arbonet_wnv`; xlsx: `cms_hai_state` |
| `html_table` | a `<table>` on a page | `cdc_tb_age_group` (wide columns) |
| `pdf_table` | a text PDF with tables | `cdc_nndss_annual_tables` |
| `tableau` | a Tableau dashboard (older entries write `portal: tableau`) | `detroit_dhd_measles_cases` |
| `dashboard_export` | CDC AtlasPlus (`flavour: atlasplus`, its only flavour) | `cdc_atlasplus_sti` |
| `odata` | an OData API | `who_gho_country` |
| `eutils` | PubMed records, by search term ([ADR 0031](../../../docs/adr/0031-pubmed-through-eutilities.md)) | `pubmed_case_reports` |

Extensions (`adapters/extensions/`) reshape a layout by name, such as wide columns to rows. A table with no year
column, or a county name that repeats across states, can gain a column beside what was sent with `label_columns`
(a staging extension; raw is untouched).

**Check how area codes read.** A bare code (digits, or two letters) can be taken for a state: `10` is also Delaware's
FIPS code, and `NE` is also Nebraska. Where the publisher's codes mean something else, declare each one in the place
column's `renamedLabels`, with the publisher's page that says so (`"10": "Region 10"`, `"NE": "Northeast"`; copy
`cdc_covid_variants`). The code is then read by its new name. Then ask for each area the source holds, and check the
label that comes back.

**None fits?** Stop. A
new type needs an ADR and a new extension needs code: neither is a config-only PR.

## 3. Catalog entry: `catalog/<id>.yaml`

`id` is `<agency>_<what>`, and is also the contract, semantic model and model name. Fields and rules:
[adding a dataset](../../../docs/dev/README.md#adding-a-dataset) step 1. `status: draft` (never `reviewed`). Every
claim in a caveat or comment names where and when you read it. What you know from your own knowledge is not a fact:
find a page that says it, or make it an open question. A note that the publisher "doesn't say" something needs the
pages read as evidence, with the date: the landing page, data dictionary, footnotes, column descriptions, and a
dashboard's notes tab, axis titles, legends and filters. A page you couldn't open is unread, not silent. Write `source.type` (`portal:` in older entries is
deprecated). `conditions.labels` is every distinct value the
publisher uses. The `gbd` block is a proposal and says so.

## 4. Contract and context: `contracts/<id>.odcs.yaml`

Both ODCS skills are **required** for every new source, run with the Skill tool, in this order.

**a. `/odcs-data-contracts`** writes the contract. Only codebook facts and exact structural facts (hard rules 1, 9);
everything else is an open question. `0.1.0`, `status: draft`. Include `conformedDimensions.place` (how place labels
reach `dim_place`), flag codes, total rows and `unreliableRule`. A `label` match that names only some of the source's
places needs `matchOnly: true`, or answers say the source covers those places alone; then say what it does cover in
the contract's `coverage` property (copy a contract of the same area type)
([docs](../../../docs/dev/README.md#adding-a-dataset) step 2;
[which field holds which fact](../../../docs/adr/0007-odcs-contracts-and-semantic-models.md#which-field-holds-which-fact-note-of-24-dec-2026-1152)).

**b. `/odcs-context`** writes a real `context` block; a contract without one isn't done. It expects to interview
people: here the publisher's documentation answers first, and what only a person could answer goes in
`openQuestions`. It adds no fact and repeats no column description. Read `cdc_nndss_weekly`'s block as the example
(most existing contracts have none).

- `instructions`: what one row is, when to use this source, and which source to use instead, specific to this table.
- `constraints`: each starts "Do not", has its own `id`, and cites a page the contract already cites. Where the
  tools give the figure with a note, write "not without saying ...".
- Synonyms, measures and dimensions already have one home here, the semantic model and catalog (step 6). Don't
  repeat them in the contract.
- `verifiedStatements`: the questions a clinician would ask of this table. Give an `answer` (SQL) only after running
  it on the real data and comparing the figure with one the publisher **prints somewhere else**, such as a report or
  a page. The API or file you loaded from doesn't count: it only shows you read it correctly. Nor does a sibling
  table of the same system: report that comparison in the PR, but as a check of consistency. With no such figure,
  record the question alone. Each
  `answer` also needs made-up rows and expected results in `tests/stored_queries/<id>.py` (copy `cdc_nndss_weekly.py`).

`uv run health-data-registry validate` replaces the skills' validator script.

## 5. Data quality

Write the rules from the profile, each with `id`, `dimension`, `severity` and a `description` that says what it
rests on. Go down this list and, for each line, write the rule or say in the PR why the source has none:

| Ask | How it is written |
|---|---|
| One row per key | `sql`: count keys with `HAVING COUNT(*) > 1` |
| Required fields; codes allowed | `required: true`; `library` `invalidValues` with `validValues` |
| Ranges | `sql` (runs everywhere); `custom` `values_between` runs in dbt only |
| Interval ends in order, estimate inside | `sql` |
| Totals reconcile, only where the publisher says they should | `sql` |
| A renamed or emptied figure column | `sql`: at least one value, severity error (the generated fill-rate check only warns) |
| Rows survive the models | `custom` `row_count_matches`, staging against raw and intermediate against staging (copy `cdc_covid_variants`); `total_matches`, written on the figure's column, where there is one to total |
| Freshness | `custom` `load_within_sla` with `slaProperties` frequency. It times our copy, not the publisher |

- "Say why none" means a line in the PR body for **every** row of this table you wrote no rule for.
- Severity `error` only for what the codebook or the table's structure guarantees. Something odd in the data is
  `warn` or an open question.
- `custom` rules are for redistributable sources only: the registry refuses them on any other, so those use `sql`
  or `library` rules.
- What a rule becomes: a named dbt test; `sql` and `library` rules also run on every snapshot and live read
  (`quality.py`). `custom` rules run in dbt only (`dq_checks.py`). Has-rows and fill-rate checks are generated.
- A failed check qualifies answers with a caveat. It never drops or changes a row (hard rules 2, 15). A check that
  could not run does block (`release_gate.py`).
- **Prove the rules can fail.** `tests/test_rules_seen_failing.py` does it for `library` rules from your fixture.
  For each `sql` rule that matters, add a test in `tests/test_source_<id>.py` that breaks a copy of the fixture
  records (`fixture_lake_helpers.built(tmp_path, DS, records)`) and asserts `fail` or `warn` in
  `manifest.quality["results"]` (each result has `test`, the rule's `id`, and `status`), never a rule error. A rule no broken input can trip is not worth writing.
  (`custom` rules are exercised by `scripts/dq_bad_fixtures.py`, a script: adding a scenario is not config.)

## 6. Semantic model: `semantic/<id>.yaml`

Counts are summed only with total rows excluded; rates, percents and estimates are never summed. Declare what makes
two figures different series (`separates`, `per_figure`), the breakdowns the publisher prints, and condition
synonyms only where the publisher's own text ties the two names, with `source`, `quote` and `note`
([docs](../../../docs/dev/README.md#adding-a-dataset) step 3). Give a weekly series its own time grain,
not yearly. There is no month grain: use the year or season as the time dimension, declare the month as a categorical
dimension with its `non_additive_reason` when figures are cumulative (copy `cdc_fluvaxview_coverage`), and check that
an answer says which month each figure is for. Also declare `generic_series` where any catalogued condition should be askable through one metric (a routing
test needs a plain question to reach the series), and say what a figure is and is not (`measureMeaning` on the contract's measure column) where the label
alone would claim more than the publisher states. No measure kind fits a count of something other than people, such
as tests done: don't declare it as cases. Leave it in the mart for `query_sql`, as `cdc_nssp_lab_positivity` does, and
say so in the PR.

## 7. dbt models

Apply `/using-dbt-for-analytics-engineering` as criteria if it is installed
([outside skills](../../../docs/dev/outside-skills.md)).

`make contracts` (`make source` runs it) writes the staging and intermediate models, their tests, raw sources, flag
and condition models, the hub port in `contracts/health-data-registry.odps.yaml`, `live_models.yml`, and a plain mart
with its contract: `fct_<id>`, every column with its type, key and value list, a status beside each optional number,
and `place_key` where place is keyed. **Never edit these**; fix the contract and run it again.

Write the mart's model contract yourself, `contracts/models/fct_<id>.odcs.yaml` at `0.1.0`, only where the plain one
won't do: a mart that renames or derives columns, or a `dim_<id>` for a denominator or covariate. Then every column has
`sourceField` or `derivedBy`, and `conformedDimensions` covers place, condition and time, or `{none: reason}`
([docs](../../../docs/dev/README.md#adding-a-dataset), "a mart that reads").

A new hub input port (a host the hub's file doesn't describe) is written by hand. A topic view in
`contracts/products/` is optional and is not part of adding a source.

## 8. Tests and changelog

All rows made up (hard rule 5), with the publisher's field names and labels. Include a blank, each flag code, and a
total row if the source has them.

- **Fixture.** `make source` drafts it from the contract the first time (`tests/fixtures/transform/`: the
  `raw_records/<id>/` rows, `LATEST` and `manifest.json`) and prints every row. Read and correct them: values as the
  publisher sends them (text stays text), `row_count` matching. It never overwrites a fixture. For a source with a
  staging extension, write it by hand from a neighbour's: `LATEST` names the snapshot, and
  `manifest.json` needs your source's id, that same new `snapshot_id`, `row_count` and a final newline.
- **No tests to copy for a plain source.** Shared tests read every stored source's fixture through its models
  (`tests/test_every_source_read.py`) and every source live (`tests/integration/test_live_every_source.py`).
- `tests/test_source_<id>.py` for what is this source's own: that its `sql` rules can fail (step 5), or an answer that
  must keep a flag. Shared setup is in `tests/fixture_lake_helpers.py` (`live_engine` is only for a source read live;
  use `built` or `passing` otherwise). `make source` runs this file when it exists.
- `transform/models/unit_tests/<id>.yml` only for a mart you wrote by hand: one test for each thing it derives.
- `tests/integration/test_live_<id>.py` (marker `network`) only where the live check needs more than the contract's
  rules and key, or the source is read with a browser. Use the helpers in `_live.py`; copying another file's `live`
  fixture name fails `make sprawl`.
- `changelog.d/<short-name>.md` ([format](../../../changelog.d/README.md)).

No question sets come with the PR, and none run by themselves. The maintainer may start the optional question tests
for a `hosting: public` source. Going live needs neither them nor `decide review`. A private source gets no question
tests, so hard rule 3's maintainer review is its review. Never add to or read `eval/sealed/`.

## 9. Run, in this order

Don't run the full suite or the full dbt build locally: the PR's CI runs everything. Run your source's own checks:

```bash
make source ID=<id>    # ID="a b c" for several
make source ID=<id> ONLY=answers   # after an edit; the last run before the PR is the full one
make docs              # only if you changed helper or tool text
```

It prints PASS or FAIL with a fix for each step: generated files, `validate`, contract versions, the fixture, the tests
about this source, its models and their tests on the fixtures, a full live read into `lake/source-check/` with the
contract's rules and `check-contracts`, answers and routing questions with and without the source. If the drafted
fixture breaks a rule, correct its rows and run it again.

**A source with no stored copy** (live-only or private tier): `make source` skips its fixture and dbt steps, so build
its models on its fixtures yourself. Install the dbt packages once, checked against their reviewed hashes. Every dbt
command runs with usage statistics off (hard rule 6):

```bash
export DBT_SEND_ANONYMOUS_USAGE_STATS=false
(cd transform && uv run dbt deps --profiles-dir . --project-dir .) && uv run python scripts/dbt_packages.py
id=<id>
mart=fct_$id    # dim_$id for a denominator or covariate; fct_research_abstracts for conference abstracts
tests="source:raw.$id stg_$id int_$id $mart int_${id}_place_keys dim_place mmwr_calendar"
bid=$(HDR_LAKE=$PWD/tests/fixtures/transform uv run health-data-registry pin-build --id-only \
  --live-only-fixtures --private-tier --out transform/target/one-pin.json | tail -1)
(cd transform && export HDR_LAKE=../tests/fixtures/transform HDR_BUILD_PIN=target/one-pin.json \
   DBT_ENV_CUSTOM_ENV_HDR_BUILD_ID=$bid HDR_TRANSFORM_DB=target/one.duckdb &&
 vars='{live_only_models: true, private_tier: true}' &&
 uv run dbt run --profiles-dir . --project-dir . --vars "$vars" --select +$mart +int_${id}_place_keys +dim_place mmwr_calendar &&
 uv run dbt test --profiles-dir . --project-dir . --vars "$vars" --indirect-selection cautious \
   --select $(echo $tests))
```

Both vars are needed: without them a live-only or private source builds nothing and reports no failure.
`--indirect-selection cautious` keeps other sources' tests out, so every node your tests read must be in the list.
For a private-tier source, the raw source is `source:private_raw.<id>`.

**Results on the real data** (redistributable sources). The refresh must be a full one: dbt reads a `--max-rows`
sample as an empty table, and every row test would pass on nothing. If a full pull is too large, say in the PR that
the dbt rules were not run on real data. The refresh writes the `sql` and `library` results to
`datasets/<id>/run_date=*/*/manifest.json` under `quality`. `make source` shows them too, but runs the
dbt tests on fixtures only. This runs them on the real data; the Census lists build `dim_place`:

```bash
export HDR_LAKE=$PWD/lake/source-check DBT_SEND_ANONYMOUS_USAGE_STATS=false
id=<id>
mart=fct_$id    # dim_$id for a denominator or covariate
tests="source:raw.$id stg_$id int_$id $mart int_${id}_place_keys dim_place mmwr_calendar"
uv run health-data-registry refresh $id census_ansi_state census_ansi_county census_ansi_place census_county_pop \
  census_state_pop_age
bid=$(uv run health-data-registry pin-build --id-only --out transform/target/dq-pin.json | tail -1)
(cd transform && export HDR_BUILD_PIN=target/dq-pin.json DBT_ENV_CUSTOM_ENV_HDR_BUILD_ID=$bid \
   HDR_TRANSFORM_DB=target/dq.duckdb &&
 uv run dbt run --profiles-dir . --project-dir . --select +$mart +int_${id}_place_keys +dim_place mmwr_calendar &&
 uv run dbt test --profiles-dir . --project-dir . --indirect-selection cautious --select $(echo $tests))
```

**A source that may not be redistributed** has no snapshot, so no manifest, and dbt reads only its fixtures. Ask it
questions instead (below): a live read runs the `sql` and `library` rules and adds a failed one to the answer as a
caveat. The PR says which caveats came back and that the dbt rules ran on fixtures only.

**Ask it questions** (`HDR_LAKE=$PWD/lake/source-check uv run health-data-registry get-series ...`; `--help` lists the
commands):

- Compare a few raw records (`raw_records/<id>/` in the scratch lake) with the publisher's response, and say in the
  PR what differs ([the one path](#the-one-path-load-then-transform)).

- Compare a few loaded figures, a total among them, with the publisher's own page or report. Say in the PR what you
  compared with; if it was only the API you loaded from, say that (a dashboard drawn by script gives you no figure to
  compare).
- Don't report that something is missing (a population, a place) before loading the source that would hold it.
- **Places:** `make source` asks up to 200 of the source's place labels one by one, and one of each level beside the
  other sources. A `CHECK` line is a label to look at. Ask yourself for any place it says it did not match or did not
  ask, and check the answer for the United States.
- **Comparisons and trends:** read the `compare_rates` and `get_trend` lines of its output. A refusal is either right
  for this source, or a fault in its series to fix.
- **Before and after:** `make source` asks the source's own questions both ways; a `CHANGED` line now reaches your
  source first. For other questions, pass the three most common on the topic as `ASK="one question; another"` to see
  which source ranks first. To read a whole answer, run the line below, plus `get-series` where an existing source
  answers, in a checkout of main and on your branch. Explain every difference in the PR: a new source can outrank an
  existing one, or add rows nobody asked for (pregnancy figures under a plain "influenza vaccination").

  ```bash
  uv run python -c "from pathlib import Path; from health_data_registry import tools; \
  from health_data_registry.registry import load_registry; r = load_registry(Path('.')); \
  print(tools.suggest_datasets(r, '<question>')); print(tools.search_datasets(r, topic='<topic>'))" \
    | grep -v ',no,' | cut -c1-200    # every source is listed; keep the ones that could answer
  ```

Then commit (`git add -A && git commit`, through the hooks; never `--no-verify`).

What turns CI red most often:

- generated files stale (edited a contract or `helpers.py` without `make contracts` / `make docs`; always after
  merging main);
- a new private source missing from `control_plane/crawl_slo.yaml` ([private stores](#private-stores));
- a mart with no `conformedDimensions`, or condition and time keyed to a different column than the catalog and
  semantic model name;
- a fixture that fails the contract's own quality rules;
- a condition label that isn't listed or doesn't compile (`tests/test_vocab_routing.py`);
- the routing check: the new source pushes another question's expected source down. Fix it in the title, summary,
  labels or aliases; if only code would fix it, stop and ask;
- tests copied between test files (`make sprawl`).

A contract changed after its first merge needs a version bump (`make contract-versions`); a new one doesn't.

## 10. The pull request

- One commit per source. Branch pushed, PR opened as a draft, filled from the template.
- Labels, from the existing ones: `type: data`, `area: data`, a `priority:`.
- The body says:
  - each source: table id, what one row is, rows, years;
  - licence and hosting, adapter type, what was not loaded and why;
  - the effect on answers, and the before-and-after questions with each difference explained;
  - what you ran and its result;
  - the **profile**, and **every rule's result on the real data**, warnings included;
  - which figures you compared with the publisher's page, and what the raw records differ in;
  - open questions, and anything only the maintainer can do.
- Done when "CI result" is green on the head. Don't review, approve or merge your own PR.
- Reviews are fresh agents ([review round](../land-pr/SKILL.md#review-round)): `/code-review`, then for a new source
  the ODCS review, then data. A new host or adapter change brings sharp-edges ahead of those, and the data review
  drops out (a round is at most three). Then one `/fix-round`.

After merge, with nothing for you to run:

| What | Who |
|---|---|
| Question sets (hard rule 17), `hosting: public` sources only; failures become issues, readiness lands by a bot PR | `golive-eval.yml`, started by the maintainer; going live doesn't wait for it |
| First pull and publication (public) | `refresh.yml`, Tuesdays ([automation](../../../docs/dev/automation.md)) |
| First private fill | `fill-private.yml`, `fill-dashboards.yml` or `crawl-doi.yml`, on schedule or by the maintainer. The source's private dataset must exist: say so in the PR |
| Server release | the release process ([distribution](../../../docs/dev/distribution.md#releasing)) |

## Private stores

Same steps, except:

**Restricted records** (`private_store: records`; Michigan and Detroit sources): still a
fixture and all three models, which run in memory on each read. Without `history`, add the id to `fill-private.yml`'s
`sources` in `control_plane/crawl_slo.yaml`; a test fails until you do.

**Conference abstracts** (`private_store: rows`; copy `shea_abstracts` and `test_private_tier_dbt.py`'s fixtures):

- `doi` supplements: each year's ISSN, volume and issue, with the `evidence` you checked, `verified` only if you
  did. `models: private_tier` and `research_columns` are required.
- Fixtures are `tests/fixtures/transform/private/<id>/year=<y>.jsonl` with its `.manifest.json`, not `raw_records`.
- Add the id to `crawl-doi.yml`'s `sources` in `control_plane/crawl_slo.yaml`.
- The mart is shared (`fct_research_abstracts`, `make contracts` adds the source). No mart contract of its own.
- Tool and helper text names the conferences (`server.py`, `helpers.py`): changing it is code and docs, so say so
  in the PR.
- A publisher without DOI supplements (as CROI) needs a crawl of its own: stop and ask.

**Published literature** (PubMed): widening the selection is a change to `pubmed_case_reports`' `term`, not a new
source.
