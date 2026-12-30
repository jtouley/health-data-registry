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
  loads as it names a stored source's, and refuses any load of a live-only source whose manifest is not synthetic.
  dbt's raw plugin (`dbt_raw.py`) checks the same markers again on the read, with or without a pin, and fails the
  build on any other load of a live-only source, or on a raw source that doesn't say whether it is live-only. The
  release gate holds any run whose manifest declares a `live_only` model or test, and any build whose pin turns the
  var on, so the var is never set in `transform/dbt_project.yml`.
- The same command compiles each model's SQL once, into `src/health_data_registry/live_models.yml`. On each live
  read the server runs it in an in-memory DuckDB over the records it just read: staging (with the lake's staging
  checks), intermediate (where the contract's quality rules run), then the mart, which is the table its answers
  come from. It never runs dbt, and nothing is written to disk: no snapshot, no raw records, no Parquet, no
  DuckDB file, no spill. The mart's own dbt tests (its row count against intermediate, the allowed statuses, its
  not-null columns and its warnings) run on every live read too, read from the mart's generated schema into the
  same file. A not-null column is an enforced constraint in dbt, which fails the build rather than reporting a
  test; the live read turns it into a check of its own. They join the contract rules' record, so a failed one is
  a plain-words caveat beside the answer and one that could not run keeps the source from answering, as a contract
  rule's does (ADR 0018). A mart test of a kind, config or argument the live read can't run as dbt does stops
  `make contracts`.
- `make transform` checks that the SQL dbt compiled for these models is the SQL the live read runs, apart from
  relation names, and the tests prove a live read writes nothing.

## Note, 25 December 2026: CDC datasets with no licence field

Some CDC datasets on data.cdc.gov have no `license` in their Socrata metadata. The text their contracts cite for them
is CDC's [Use of Agency Materials](https://www.cdc.gov/other/agencymaterials.html) page (read 25 December 2026):

- Most information on the CDC and ATSDR websites is not subject to copyright, is in the public domain, and may be
  used or reproduced without permission.
- The exceptions it names: materials developed by government contractors or grantees or licensed from a third party;
  works of state and local governments, which may be protected by copyright; and copyright law in other countries.
  Copyright-protected materials should include a copyright statement.
- For public-domain content it asks for attribution to CDC, a clear statement of no endorsement, no change to the
  substantive content, and a statement that the material is otherwise available on the agency website for no charge.

The page speaks of CDC's websites in general and names no dataset. A contract that relies on it should cite it in
`licenceSource` and evidence, say whether its dataset's metadata carries a copyright statement, and keep what is
left as an open question, as `cdc_fluvaxview_coverage` and `cdc_heptracker` do.

## Note, 25 December 2026: live sources' intermediate and mart tables are saved, privately, and answer from there

The maintainer's decisions of 25 December 2026, relayed in the lead session session_01TipAHLZan3wdSdyhFTcNzr: "we
don't save the raw, we do save the intermediates, since they're now our data", and that a question shouldn't wait
for the publisher when a saved copy exists, because a dashboard read takes minutes and a doctor shouldn't wait for
it. They replace the parts of the note above that say nothing of a live-only source is written to disk.

- For every source read live, a scheduled job (`keep-live.yml`, running `ingest`) reads it as often as its catalog's
  `refresh` says and saves its intermediate and mart tables in one private Hugging Face dataset, a folder per source
  (`kept_live.py`). The raw response, the raw records and the staging rows are never saved. The job runs the code of
  the release the hosted server serves, so the server can read the copy.
- Each copy carries the pages it was read from, when, the sha256 of their bytes (not the bytes), the contract
  version and the data checks. A copy is never rewritten, and a read that found the same figures adds none.
- The copies are never published or mirrored. WHO's, Michigan's and Stanford's terms still hold for them.
- A question is answered from the newest saved mart, as from any stored source: it says when it was read and the
  period it runs through, where the source has a time column that orders (otherwise the date read only). The
  publisher is read, as before, only when there is no copy the current contract and models can read.
- A saved copy's data checks count as a stored copy's do: a failed one is said beside the answer, and one that did
  not run holds the copy back.
- The server stores nothing from a live read. It keeps a downloaded copy of the newest saved mart, readable by its
  owner only.
- To remove one source's copies for good, `purge` deletes its folder and squashes the shared dataset's history.

## Note, 30 December 2026: the hosted server answers from the saved tables only

The maintainer's decision of 30 December 2026. It replaces, for the hosted server, "The publisher is read, as
before, only when there is no copy the current contract and models can read" above. A local install is unchanged.

- A hosted question never reads a publisher. It is answered from the newest saved mart that the current contract and
  compiled models read. With none, the answer says the source's figures aren't loaded yet, gives the publisher's
  page, and offers the other sources.
- A newer copy saved for another release is passed over, so a copy written ahead of a deploy never hides the one the
  running server reads. Copies are never rewritten.
- `deploy-space.yml` has `keep-live.yml` read the sources under the new release's contracts before the server
  switches to it. A failed or unfinished run does not hold the deploy; it is a warning in the
  deploy's summary, and the next daily run carries on.
- Each run writes a small index beside a source's copies (the newest copy of each contract text and compiled models,
  with its read date), and the server reads the copy it names, so no question walks a source's history.
- A source with no copy the served release reads is due at the next daily run. An up-to-date one is asked nothing.
