# 0022. Data currency: declared in the contract, observed per load and build, said in every answer

- **Status:** Proposed
- **Date:** 2026-12-11
- **Spec:** none; the maintainer's requirement of 11 Dec 2026: "the context in the contracts and data marts/data
  product contracts need to know the cutoffs, as well as the metadata of when the data is from. This is control
  plane contract level metadata."
- **Related:**
  - [ADR 0003](0003-provenance-on-every-result.md): provenance on every result
  - [ADR 0007](0007-odcs-contracts-and-semantic-models.md): ODCS contracts and the contract facts rule
  - [ADR 0015](0015-elt-raw-data-stored-as-sent.md): ELT, metadata in the manifest, never in values
  - [ADR 0017](0017-immutable-raw-reproducible-builds.md): the build manifest
  - [ADR 0018](0018-show-everything-qualify-dont-decide.md): qualify, don't decide
  - issues [#587](https://github.com/jtouley/health-data-registry/issues/587) (answers don't say when newer data
    failed to load) and [#673](https://github.com/jtouley/health-data-registry/issues/673) (ILINet's season range);
    pull requests [#664](https://github.com/jtouley/health-data-registry/pull/664) (ILINet's 21-day rule) and
    [#387](https://github.com/jtouley/health-data-registry/pull/387) (the publisher's provisional mark per row)
  - hard rules 1 (facts that change a number), 8 (provenance), 12 (built for clinicians), 15 (ELT), 16 (nothing
    hard-coded) and 17 (no snapshot ids or contract versions in replies) in
    [CLAUDE.md](../../CLAUDE.md#hard-rules)

"Hard rule N" below means rule N in [CLAUDE.md, Hard rules](../../CLAUDE.md#hard-rules).

## Context

In a physician test, Claude could not tell how current each number was. It wrote "GBD ends in 2023", "the
registry's NNDSS data starts in 2022" and "data through week 45" by hand, and some of it was wrong. Nothing in an
answer told it. What exists today:

- **Catalog.** `years: {start, end}` and `refresh` (e.g. `weekly`) per entry, written by hand and not checked
  against the data. `years.end: null` reads as "present" whether or not the publisher still adds to it.
- **Contract.** `slaProperties` with `frequency` only (e.g. `{property: frequency, value: 1, unit: w}` on
  `cdc_nndss_weekly`) and a `customProperties[refresh]` copy of the catalog's. `dq_checks.py` turns `frequency` into
  the `load_within_refresh` warning, which times our load, not the data: a weekly refresh into an empty lake always
  passes it, as the NNDSS contract's open question says.
- **Snapshot manifest.** `retrieved_at` and, for a hub release, `release_ref` and `run_date`. No record of the
  latest period present, and none of the publisher's own "updated" time (Socrata's `rowsUpdatedAt`, an HTTP
  `Last-Modified`), though the fetch sees both.
- **Build manifest.** Pins each source's snapshot id and hashes; nothing about what period the build covers.
- **Answers.** `list_sources` and `describe_dataset` show the catalog's years and `last_fetched`. Rows carry
  `period_status` (provisional, incomplete, running total), and #387 adds the publisher's own provisional mark per
  row. Nothing says "data through", nothing says how late the publisher usually is, and nothing says the data has
  stopped arriving.
- **One-off staleness rules.** ILINet (#664) adds a `sql` quality rule that warns when the newest `week_end` is
  more than 21 days before the load, with the 21 written into the rule, because the check registry has no data-age
  check that reads `slaProperties`. #587 found that a failed refresh leaves answers on the last good snapshot with
  no word to the clinician.

Three different things are being asked for, and they need three different homes:

1. **What the publisher says about its timing**: a fact about the source. It changes how a number is read
   (provisional or final), so hard rule 1 applies: it comes from the publisher's own words, or it is an open
   question.
2. **What a given copy actually holds**: a fact about one load or one build. Hard rule 15 puts it in the manifest,
   never in a value.
3. **Whether that copy is late against what the publisher says**: a comparison of 1 and 2 with the clock. The
   tolerance is a threshold, so hard rule 16 puts it in control-plane config.

## Decision

### 1. Declared: the contract states the publisher's timing, each value cited

Every dataset contract (and every model contract whose mart serves a period) declares its currency. Nothing here
is inferred from the data, from another source or from memory; a value with no publisher statement behind it is
left out and written as an open question in the contract (hard rule 1).

**ODCS `slaProperties`, where ODCS has the word** (ODCS v3.2.0 service-level properties):

| Property | Meaning here | Example (to be cited in the contract PR) |
|---|---|---|
| `frequency` | How often the publisher releases new periods (already present) | NNDSS weekly: `value: 1, unit: w` |
| `latency` | The publisher's usual lag from a period's end to its first publication; `element` names the period column | NNDSS weekly: about 1–2 weeks; ABCs: about 2 years |
| `timeOfAvailability` | The publisher's stated release day or time, where it states one | "Thursdays" for a weekly table, if the publisher says so |

Each item's `description` quotes the publisher's own words and gives the https page they come from; an item
without both is refused when the registry loads. A range ("1–2 weeks") is declared as its upper
bound in `value` with the range in `description`, so the overdue check (section 3) never fires inside the
publisher's own stated range.

**`customProperties[currency]`, for what ODCS has no word for:**

```yaml
customProperties:
  - property: currency
    value:
      periodColumn: mmwr_year            # the semantic model's time dimension this applies to
      firstPeriod: {value: "2022", source: "https://...", quote: "..."}
      ongoing: {value: true, source: "https://...", quote: "..."}   # still being added to; false when discontinued
      finality:                           # when a period counts as final, provisional or restated
        - periods: "reporting years 2024 and 2025"
          status: provisional
          source: "https://..."
          quote: "..."
        - periods: "<the years the publisher calls final>"
          status: final
          note: "<where the final counts are published, e.g. an annual table>"
          source: "https://..."
          quote: "..."
      cutoffs:                            # the publisher's own freeze, close-out or case-definition change dates
        - date: "<date>"
          what: "<e.g. counts are confirmed cases only from this date>"
          source: "https://..."
          quote: "..."
    description: "When the data is from and how final it is, each value in the publisher's own words."
```

The values above show the shape; each contract PR fills them from the publisher's own pages or leaves them out.

- Every item has an https `source` and a `quote` from it; the registry refuses one without them when it loads
  (`health-data-registry validate`, CI), as it does other contract facts. An item the publisher doesn't state is
  absent, with an open question naming what is missing.
- `finality` is per period and per dataset. #387's per-row marks (`provisionalFlag`, `datasetStatus`) stay the
  publisher's own label on a row and win over it on that row; `finality` covers what no row says, such as which
  years a footnote calls provisional, or that a later annual table restates the weekly one.
- The catalog's `years.start` and `refresh` must agree with `firstPeriod` and `frequency`; `validate` fails on a
  difference. The catalog keeps them for search; the contract is where they are declared and reviewed.
- `customProperties[currency]` and new SLA items are the `rules` change class (they change how answers read the
  same rows), so a change to them needs a minor bump and a rebuilt release. The `_change_classes.yaml` rule for
  `customProperties[currency]` lands first, in a PR that changes nothing else (section 6). Until it does, the path
  falls to `default` (`schema`), which only demands a larger bump: it fails safe.

### 2. Observed: each load and each build records what it holds

Metadata about a copy goes in its manifest, never into a value (hard rule 15).

**Snapshot manifest** (`store.Manifest`), a new `currency` key written at load:

- `data_through`: the latest period present, read from the declared `periodColumn` through the same contract-driven
  typed projection staging uses (`staging.py`). One overall value, plus one per place (the semantic model's
  geography dimension) wherever a place's latest period differs from the overall one, so "Michigan through week 45,
  the US through week 47" is recorded, not guessed. Per condition or series it is computed on read for the rows an
  answer returns, since those rows already carry their periods.
- `first_period`: the earliest period present, for comparison with the declared `firstPeriod`.
- `publisher_as_of`: the publisher's own "updated" time where its response gives one, as sent, with the field it
  came from (`{"value": "...", "from": "socrata rowsUpdatedAt"}` or `"from": "http Last-Modified"`). None when the
  publisher gives none; never the fetch time standing in for it.
- `retrieved_at` stays as it is.

Existing snapshots are never rewritten (hard rule 15). For a snapshot without the key, the read path computes
`data_through` the same way from the snapshot's own data and says `publisher_as_of` was not recorded for that copy.

**Build manifest** (`build_manifest.py`): each pinned source's entry copies its snapshot's `currency`, so a build
records the period every input covered. The hub release carries it in the release manifest (`publish.py`), and the
hosted server reads it from the release it serves (`hub.py`): the answer's "checked" date is the release's, and its
`release_ref` stays in provenance.

**dbt.** `transform_gen.py` writes the declared currency into each source's mart schema as model `meta.currency`
(generated from the contract, never hand-written), and a generated model `int_<id>_currency` (one row per place,
`max` of the period column over staging) gives `data_through` inside the build, from the same raw source, with a
test that it matches the snapshot manifest's value for the pinned load. Fact marts keep their `period_status`
column (#387); no new per-row column is needed for currency.

**ODPS.** Each output port in `contracts/health-data-registry.odps.yaml` carries the port's `frequency` and
`latency` as ODPS `sla` items, generated from the contract, and the release manifest carries the observed values;
the data product never states a date of its own.

### 3. Derived: overdue against the declared cadence

A copy is **overdue** when, on the day of the answer, the next period should already be out by the publisher's own
timing and it is not in the copy:

    expected_next = end of data_through + frequency + latency
    overdue       = today > expected_next + grace

- `grace` comes from control-plane config, `control_plane/currency.yaml` (hard rule 16), keyed by frequency with an
  optional per-dataset override, read by the code that applies it, and changed only in a PR that changes nothing
  else. No number is written in code or in a rule's SQL.
- With no declared `latency`, there is no overdue verdict: the answer says how current the copy is and that the
  publisher's usual lag is not stated (ADR 0018: qualify, don't decide). It never blocks.
- Overdue is about the data. Two other states are about our copy, and each gets its own plain caveat, never merged
  into "stale":
  - **Not refreshed**: the last successful load is older than `frequency + grace` (what `load_within_refresh` checks
    today).
  - **Refresh failed** (#587): the last refresh attempt failed (`access.FailureStreaks`; for the hosted server, the
    release gate's serving log), so newer data may exist that we did not load.
- ILINet's 21-day `sql` rule (#664) becomes an instance: ILINet declares `frequency` and `latency` from FluView's
  own words, the grace comes from the config, and the hand-written rule is removed in the PR that ports it.
- A `data_through_within_sla` check type joins `dq_checks.CHECK_TYPES`, reading `frequency`, `latency` and the
  config's grace, so the same verdict runs in the dbt build (a warning, never a hold) and on the read path.

### 4. Said in every answer, in plain words

Every data and analysis tool's notes carry one currency line per source used, built only from sections 1 to 3:

> Data through week 47 of 2026 (week ending 28 Nov 2026); CDC updates this weekly, usually 1–2 weeks after the
> week ends; checked 11 Dec 2026. Weeks of 2025 and 2026 are provisional and may change.

- **list_sources**: columns `data_through`, `updated` (cadence and usual lag in words), `checked` and `currency`
  (`current`, `overdue`, `not refreshed`, `refresh failed`, or `lag not stated`).
- **describe_dataset**: a "How current" section: first period, data through (with places that lag), cadence, usual
  lag, release day, which periods are provisional or final and why, and the publisher's cutoffs, each with its
  source.
- **get_provenance**: `publisher_as_of` with the field it came from, `retrieved_at`, and for the hosted server the
  release read (by date in words; its reference only as the audit column it already is).
- **list_caveats**: overdue, not refreshed, refresh failed, provisional periods and cutoffs that fall inside the
  answer's years, each citing its source.
- Rows whose period the declared `finality` calls provisional say so in `period_status` where #387's per-row mark
  doesn't already.
- Replies name periods and dates in words. They never name a snapshot id, build id, contract version or hash
  (hard rule 17); those stay in the audit columns.

### 5. Scope

Currency is declared per contract, not per tool, so a new source gets it from its contract with no code. Model
contracts (marts) inherit their source's currency unless they declare their own. Restricted live sources (WHO GHO)
record `data_through` and `publisher_as_of` in the in-memory read's provenance, never stored. GBD's own currency is
the IHME connector's to state; this server never states it (ADR 0004).

### 6. Order of work

Each step is its own PR on the full review cycle.

1. This ADR.
2. Config, each in a PR that changes nothing else: the `_change_classes.yaml` rule placing
   `customProperties[currency]` in `rules`, and `control_plane/currency.yaml` with the grace per frequency (values
   for the maintainer to set).
3. Registry, manifest and answers: parse and validate `currency` and the SLA items; record `currency` in the
   snapshot manifest; the overdue verdict and its caveats (folding in #587's failed-refresh caveat); the answer line
   in every tool. Declared on `cdc_nndss_weekly`, the ABCs contracts and `census_county_pop` first, with each value
   cited or left as an open question; each contract gets its minor bump and a re-pull.
4. Build and product: build manifest, release manifest and hosted read; `meta.currency` and `int_<id>_currency` in
   dbt; ODPS port SLAs; the `data_through_within_sla` check type.
5. ILINet ported to the check type, its 21-day rule removed; then every other contract, a few per PR.

## Consequences

- A physician sees, beside every number, how recent it is, how often the publisher updates it, when we last
  checked and whether recent periods may still change, all from declared and recorded metadata. Claude no longer
  has to write "data through week 45" from memory.
- Contracts get longer, and many first drafts will carry open questions instead of values, because publishers often
  don't state their lag or when a year is final. That is the intended outcome: an unknown lag is shown as unknown,
  and no overdue verdict is given without one.
- `years` in the catalog stops being the place a period is decided; `validate` catches drift between the two.
- The snapshot manifest gains a key; older snapshots stay as they are and are read with a computed `data_through`.
- One-off staleness rules like ILINet's go away; a new grace or threshold is a config PR for the maintainer.
- Contract changes under section 1 are `rules` changes: each needs a minor bump and a rebuilt release, so currency
  for the existing sources rolls out over several PRs, not one.
