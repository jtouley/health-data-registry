# 0009. Licences decide what is mirrored

- **Status:** Accepted
- **Date:** 2026-11-24
- **Spec:** "Hosting and storage"; "Privacy and licences"

## Context

US federal data is public domain. WHO data is under non-commercial terms. GBD has its own non-commercial terms.
State and county reports vary. Mirroring data whose terms limit redistribution would breach them.

## Decision

- Each catalog entry records the source's licence and terms. They come back with every result.
- Sources whose terms allow redistribution, such as US federal data, are snapshotted, and may be published to a
  public Hugging Face dataset.
- Sources whose terms limit redistribution, such as WHO, are not mirrored. They are fetched from the publisher
  onto the user's own machine (with the local server, by `refresh`), never published, and their terms show with
  each result.
- GBD is never fetched at all ([ADR 0004](0004-aligned-data-no-gbd-verdicts.md)).
- Data is never committed to the repo, whatever its licence, except tiny test fixtures.

## Consequences

- Restricted sources are slower and depend on the publisher being up.
- Adding a source means reading its terms first; unclear terms mean run-time fetch, not a mirror.
- Data terms texts go in `licenses/`.

## Note, 2 December 2026: live-only sources are modelled in memory

The maintainer's decision of 2 December 2026: every source has staging, intermediate and mart models, the live-only
ones too (licence `redistribution: false`, read from the publisher per question). Nothing about storage changes,
and this decision holds:

- `make contracts` generates `stg_<id>` and `int_<id>` for each live-only source from its contract, and its mart
  from the mart's own model contract in `contracts/models/` (whose `source` is the dataset), like any other
  source's, all tagged `live_only`. On the lake they are disabled (the dbt var
  `live_only_models` is off), so a refresh's `dbt build` never builds them and the release gate does not expect
  them. `make transform` turns them on and builds and tests them on hand-written synthetic rows in
  `tests/fixtures/transform/` (hard rule 5). Its build pin (`pin-build --live-only-fixtures`) names those synthetic
  loads as it names a stored source's, and refuses any load of a live-only source whose manifest is not synthetic
  by every marker (licence, contract version and source hosts). The release gate holds any build that was given
  the var on its command line, pins it in `dbt_project.yml`, enabled a `live_only` model or pinned a live-only
  source's load.
- The same command compiles each model's SQL once, into `src/health_data_registry/live_models.yml`. On each live
  read the server runs it in an in-memory DuckDB over the records it just read: staging (with the lake's staging
  checks), intermediate (where the contract's quality rules run), then the mart, which is the table its answers
  come from. It never runs dbt, and nothing is written to disk: no snapshot, no raw records, no Parquet, no
  DuckDB file, no spill.
- `make transform` checks that the SQL dbt compiled for these models is the SQL the live read runs, apart from
  relation names, and the tests prove a live read writes nothing. The mart's own dbt tests (its row count against
  intermediate, accepted values, not-null constraints) run only in that fixture build, not on each live read. That
  is enough while each live mart is a projection of its intermediate model with no filter or join; a mart that
  gains one needs its checks run in memory too.
