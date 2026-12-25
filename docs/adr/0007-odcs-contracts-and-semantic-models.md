# 0007. ODCS v3.2.0 contracts and dbt-style semantic models; the contract facts rule

- **Status:** Accepted
- **Date:** 2026-11-24
- **Spec:** "Semantic layer"

## Context

The user must never be asked which file, which column, which code means missing, which row is the total, or how to
join two tables. Those facts need a home that is reviewable, versioned and standard.

## Decision

Each dataset gets two YAML files, reviewed in pull requests:

- `contracts/<id>.odcs.yaml`, an [ODCS v3.2.0](https://bitol-io.github.io/open-data-contract-standard/latest/)
  contract: schema objects and properties with `logicalType` / `physicalType`, `semanticType`, `enum`, `quality`
  rules (missing codes, ranges, row counts), `relationships`, `authoritativeDefinitions` (the publisher's
  codebook), and `customProperties` for licence, citation and refresh cadence.
- `semantic/<id>.yaml`, a dbt-style semantic model (MetricFlow concepts): entities, dimensions, measures and metrics,
  each metric with its aggregation rule.

Rules carried over from the earlier contract work (ADR017):

1. A fact that changes a number comes only from the publisher's own codebook, an exact structural fact, or a
   maintainer's reviewed declaration. Anything else is an open question in the contract, never a guess.
2. Frequency tables sum their count column and exclude total rows. Estimate and rate tables are never summed.
3. Contracts may be drafted by inference and a model, but merge only after a maintainer reviews them.
4. SNOMED CT is licensed per country; it stays optional and is never bundled.

## Which field holds which fact (note of 24 Dec 2026, #1152)

A fact goes in the standard's own field where ODCS v3.2.0 has one, and in `customProperties` only where it doesn't.
It has one home: the code reads it there, and it isn't repeated, but for the two copies named below, each kept in step
by a test or a generator.

| Fact | Where it goes |
|---|---|
| What a flag code means, where the publisher documents every code | `enum`: a short `label` for each value, and a `description` with the full meaning where the publisher gives more |
| What a flag code means, where it doesn't | `customProperties.flagCodes`, marked "Known codes, list may not be complete" |
| What a reader or an AI tool must not do with the data | `context.constraints`, one each, with `authoritativeDefinitions` for its source |
| How to use the data, in a few sentences | `context.instructions`: on the contract for what holds everywhere, on the table for what is specific to it |
| Questions people ask of it | `context.verifiedStatements`, with an `answer` only where its result has been compared with the publisher's own figures |
| What the code acts on, such as the code that means "not reported" | A custom property (`noCasesCode`): `context` guides a reader and enforces nothing |

- **`enum` lists the codes the publisher documents.** Its codebook, legend or column text has to give the list. A
  data check on the codes seen so far isn't evidence that there are no others (rule 1).
- **A code outside `enum` is not refused here,** though a reader of the standard would expect it. The row is kept as
  published, the code is returned and reported, and the check's severity is what the contract gives it (ADR 0018).
- **`context` adds no facts and no advice.** It says only what the contract, its cited sources or the semantic model
  already declare, and it doesn't repeat a column's description. Where our tools give a figure with a note (ADR 0018), it says "not without saying ...", never a
  flat ban.
- A mart repeats its source's `enum` on the flag columns it passes on. `make contracts` writes it.
- An `invalidValues` rule repeats its column's `enum`, because ODCS has no rule that reads the `enum`. The rule drives
  the data check and the `enum` the meanings; a test fails if the two lists differ.
- `validate` checks every contract against the official ODCS v3.2.0 JSON schema, kept in
  `src/health_data_registry/schemas/`. Nothing is fetched.

## Consequences

- Every fact the server relies on is visible in a diff.
- An unresolved open question makes the affected metric decline rather than guess.
- Shared dimensions (ICD, GBD causes, ISO 3166 and FIPS, UCUM) make "Michigan", "MI" and FIPS 26 one place.
- Maintainer review is a bottleneck by design.
