# Review checklist

Run this against a contract (and its catalog entry, semantic model and model contract) before moving past step 2,
and again on the whole change before landing. A review agent on a data PR uses it as its criteria. For each item,
record one of: **holds**, **fixed** (what changed), **open question** (added to `openQuestions`), or **blocks**
(why). Put the list in the PR body.

The point of each item is a way a clinician could be given a wrong number. Cite the file and the path or line.

## A. Source and catalog

1. In scope (hard rule 11): infectious disease, a Census denominator, or an area-level covariate with no
   conditions, series or GBD cause.
2. Primary source (hard rule 6): `source.host` is the publisher's own, over HTTPS; `codebook_url` is the
   publisher's documentation, not a secondary write-up.
3. Licence and hosting agree (hard rule 10): `hosting: public` only with `licence.redistribution: true`; a
   restricted licence is live-only or `private_store`, and its terms show with every result.
4. Access policy: `government_host` only for a host on the reviewed list; nothing in the change works around a
   robots.txt disallow on another host or a 401/403 block.
5. Live-only or not stored: `dbt_models` declares `pending` (with its issue) or `exempt` (with the maintainer's
   decision), or the models exist. A `pending` entry whose models now exist must be removed.

## B. Contract (ODCS v3.2.0)

6. The vendored validator passes (`.claude/skills/odcs-data-contracts/scripts/validate_contract.py`), and so does
   `uv run health-data-registry validate`. A contract listed in `KNOWN_INVALID` of
   `tests/test_contract_schemas.py` that this change touches is fixed and removed from the list.
7. `version` is `0.1.0` for a new contract; a changed one has the bump `make contract-versions` asks for, above
   main's.
8. Every fact that changes a number (a unit, a code's meaning, a total-row predicate, a missing code, a
   denominator, a partial place, a rename, a quality bound) cites the publisher's codebook, an exact structural
   fact, or a maintainer's recorded declaration. Anything else is in `openQuestions`, not in a value.
9. Grain: `dataGranularityDescription` says what one row is. A key is declared (`primaryKey`) only where the
   publisher's documentation or the structure confirms it; otherwise it is an open question (and a model contract
   may watch it as `candidateKey`).
10. `totalRows` is declared: a predicate that matches exactly the publisher's total and summary rows, or `none`
    with a reason the table has none.
11. Flags: each flag column has `flagFor` and `flagCodes` with meanings quoted from the codebook; no flag column
    has `missingCodes`; a "not reported" code is the column's `noCasesCode`, so `-` is never read as 0.
12. `missingCodes` are only codes the codebook says mean "no value", and only on value columns.
13. Every column: a clinical description (not its name restated), `role`, a `unit` on measures, `required` only
    where a value is guaranteed, and `sourceField` matching the publisher's field exactly.
14. Quality rules assert only what the codebook or structure states, each with `dimension`, `severity`, one
    comparator (`mustBe` for an exact value, never `mustBeBetween` with equal bounds) and a description quoting
    its source. Nothing asserted from looking at one load's data.
15. Fill-rate: every column that may be empty by design says `mayBeEmpty: true` with why; nothing else is marked
    so to quiet a check.
16. Restricted terms, citation and `openQuestions` are present and current.

## C. Semantic model and context

17. Dimensions whose values overlap or count different things are `non_additive: true` with a reason in clinical
    words; time dimensions declare their `grain`.
18. Rates, percents and estimates use `aggregation: none`; counts are summed only with total rows excluded; a
    running total is `cumulative_latest` with `order_by`, and a restatement sits beside it, never in its place.
19. Every estimate, percent or rate metric names its published uncertainty bounds, or says `uncertainty: none`
    with the reason.
20. Series state `case_status` and `case_definition` where the publisher does; a figure that isn't a measure of
    the disease itself (deaths share, vaccination coverage) has `asked_with`.
21. Any `context`, `synonyms` or `verifiedStatements` cite the codebook or a go-live eval finding; a
    `verifiedStatements` answer is the publisher's own figure; everything else is an open question.

## D. Models

22. No file with the generated header was edited by hand; `make contracts` and `make docs` leave no diff.
23. The mart is generated from a model contract with `source`; no hand-written mart SQL; a generator change is
    general, tested and in its own commit.
24. `conformedDimensions` declares place, condition (the catalog's condition column) and time (the semantic
    model's time dimension), or `{none: <reason>}` for each.
25. The mart carries each flag with its meaning and `_not_reported`, `is_total_row`, interval bounds, partial-place
    notes, period grain, `snapshot_id` and `raw_sha256`; no row is removed, added or summed.
26. Synthetic fixtures and unit tests cover a not-reported value, a total row and each derivation; no real data
    is committed.
27. Nothing hard-coded: no dataset id, condition, place, measure, unit, flag code, threshold or per-source branch
    in Python or SQL.

## E. Go-live

28. The go-live results are linked (three new sets, each at 80% or more), or the PR says the gate is pending and
    the dataset is not yet live. A failing run's fix items are each fixed in the step they name or filed.
