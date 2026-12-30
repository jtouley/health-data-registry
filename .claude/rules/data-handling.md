---
paths:
  - "src/health_data_registry/adapters/**"
  - "src/health_data_registry/{crawl,store,ingest,staging,live,kept_live,listing,landing,checkpoint,private,private_fill,private_listing,dbt_raw,transform_gen,mart_contract,eutils_harvest,doi_harvest,openalex_harvest}.py"
  - "transform/**"
  - "contracts/**"
  - "tests/**"
  - ".gitignore"
---

# Patient data, raw data and the transform layer

Full text of these hard rules; CLAUDE.md, "Hard rules", has the short forms.

## Rule 4

4. **No patient data.** No upload or local-file tool, ever. Tools read only catalogued public sources. Never join
   record-level public-use files to anything that could re-identify a person; keep publishers' suppression flags.

## Rule 5

5. **No data in git.** Snapshots, raw fetches, Parquet and DuckDB files stay out of the repo (`lake/` is ignored).
   Tests use synthetic data and tiny hand-written fixtures only; live checks fetch at test time, write nothing, and
   are marked `network`.

## Rule 9

9. **No LLM extraction into stored data.** Model output is a suggestion for a reviewer, never a stored fact
   ([ADR 0006](../../docs/adr/0006-no-llm-extraction.md)).

## Rule 15

15. **ELT, not ETL** ([ADR 0015](../../docs/adr/0015-elt-raw-data-stored-as-sent.md), proposed; audit in
    [#104](https://github.com/jtouley/health-data-registry/issues/104)). The raw layer (each load's
    `raw_records/<id>/<snapshot_id>.ndjson`, which dbt reads as its raw source) holds publisher data exactly as
    the publisher sent it. We may add metadata, but we never change a value the publisher sent; changes happen
    later, in staging and the dbt models. Metadata we add has its type declared up front in the contract and is
    written in that type, or the load step (`crawl.py` and `store.py`) records it in the snapshot's
    `manifest.json` instead of changing the dataset.
    - Ingestion gets the data in ([ADR 0029](../../docs/adr/0029-ingestion-gets-the-data-in.md), proposed): each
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

## The transform layer

The transform layer is a real dbt project on DuckDB (`transform/`, owner decision of 25 Nov): raw → staging →
intermediate → marts. Staging is generated from each ODCS contract (`make contracts`); it types the load the
build's pin names (the dataset's LATEST pointer, resolved once by `pin-build` before dbt runs) and runs only the
source's declared staging extensions (ADR 0016), which may reshape, and so change the grain, or read a published
period into a declared date field, but never change a published value or drop a data row (a codebook's own rows
stay in the raw layer). A repeated key fails a test. Business rules live in intermediate models, and every contract quality
rule becomes a named dbt test. The MCP server stays the read layer on top. The dbt skills apply
to `transform/`, to `semantic/` (dbt-style metric YAML), to `registry.py`, which loads and cross-checks the
models, and to `query.py`, which compiles their metrics to SQL.

Every input is a raw source or a control-plane export with an ODCS contract: no seeds, no data files (a test enforces
it); CI's synthetic lake is tests/fixtures/transform/.
