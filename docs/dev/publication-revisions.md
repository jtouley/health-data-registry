# Checking compare_publications against CDC's own tables

`compare_publications` (`revisions.py`) sets a year's NNDSS count, as CDC first printed it, beside CDC's later
printings of it: the year's weekly table, the next year's weekly table (its prior-year column) and, for a whole
year, CDC's finalized annual table. This page is the repeatable QA for that comparison (#903): an optional network check, then a short
procedure that compares the tool's own answer with what the check printed. Both read CDC's tables at the time they
run. No CDC figure is ever committed (hard rule 5), and the tests in git stay synthetic
(`tests/test_compare_publications.py`).

## What is compared

The reference case is clinical *Candida auris* in 2023, because CDC changed what it counts that year (confirmed and
probable cases through 2022, confirmed cases only from 2023; `caseStatusByCondition` in the weekly contract):

| Printing | Where | What it holds for 2023 |
|---|---|---|
| The original weekly figure | 2023 week 52 weekly table (`cdc_nndss_weekly`, the current-year running total, `m3`) | Cases reported in weeks 1-52 of 2023, as of that table |
| The later weekly figure | 2024 week 52 weekly table (the prior-year running total, `m4`) | CDC's figure for 2023 to week 52, printed a year later (whether it counts exactly what `m3` counts is an open question in the weekly contract) |
| The finalized figure | 2023 annual Table 2d (`cdc_nndss_annual_tables`, [CDC Stacks 251101](https://stacks.cdc.gov/view/cdc/251101)) | CDC's finalized count for 2023 |

2023 has 52 MMWR weeks, so week 52 covers the whole year. That is the only comparison the finalized table belongs
in; for part of a year, the tool doesn't show it.

## Step 1: the network check

```bash
uv run pytest tests/integration/test_live_nndss_table2d_reconcile.py -m network -s -p no:randomly -n0
```

It fetches the two weekly tables from data.cdc.gov and Table 2d from CDC Stacks (through the crawler's polite
getter, which keeps Stacks' 10-second crawl delay), matches the areas with the same rules the tool uses
(`revisions.match_key` and the semantic model's `finalizes` declaration) and writes nothing. It also runs nightly
with the other live checks ([automation.md](automation.md#nightly-live-checks-live-checksyml)).

It checks structure only:

- Table 2d prints the header the semantic model declares, for 2023, and its column adds up to its own printed
  totals.
- Every declared area link (US residents, US territories, non-US residents and New York City) names a row that all
  three tables print.
- No area matches more than once in any one table.
- The 50 states, DC, New York City, New York without New York City and Puerto Rico match across all three.
- Every cell is either a number or one of its publisher's declared codes (`-`, `N`, `U` in the weekly tables; `—`,
  `N`, `U` in Table 2d).

It never checks that the printings agree. They are different publications, and a difference between them is data
for the researcher, not a defect (ADR 0018). The check doesn't claim that a later weekly figure is final because it
equals the finalized one, and it doesn't read a reason into a change's direction.

With `-s`, the last test prints the three-way table (one line per matched area: the original weekly figure, the
later weekly figure and the finalized figure, or each printing's code), followed by counts of how the three relate.
Keep this output for step 2. Don't commit it.

## Step 2: compare the tool's answer

On a lake where both sources have been refreshed (`uv run health-data-registry refresh cdc_nndss_weekly` and
`uv run health-data-registry refresh cdc_nndss_annual_tables`), ask the tool for the same comparison:

```bash
uv run health-data-registry compare-publications "Candida auris, clinical" --year 2023 --week 52
```

For each area in step 1's table, check that:

1. `original_value`, `later_value` and `final_value` are the three numbers step 1 printed, or are empty where step 1
   printed a code, with that code in `original_flag`, `later_flag` or `final_flag`.
2. `difference` is the later figure minus the original one, and `final_minus_original` and `final_minus_later` are
   the finalized figure minus each, only where both figures are numbers. A code never becomes 0.
3. The publisher's national row (`US RESIDENTS`) is shown apart from the areas, and summary rows (census
   divisions, `TOTAL`) aren't counted as areas.
4. Every area that step 1 doesn't list has a `final_state` that starts "not matched", and the answer's notes name the
   finalized rows left unmatched. They are the census divisions, `Total` and the territories other than Puerto
   Rico, which no declaration links yet.

If the lake's copies are older than the publisher's current tables, a figure can differ from step 1 only because
CDC reprinted it. Compare `retrieved_at` and `final_retrieved_at` with the date of step 1's run before treating a
difference as a defect.

Record the result (the date, the commit, and pass or what differed) on the issue that asked for the check, in words.
Leave the figures out of the comment.

## When it fails

- **Step 1 fails on structure.** CDC changed a table: a header, an area name, a code or Table 2d's own totals.
  Treat it as a contract change (bump the contract and re-pull), or a change to the `finalizes` declaration in
  `semantic/cdc_nndss_annual_tables.yaml` for the maintainer's review (hard rule 3). Don't edit the check to pass.
- **Step 2 differs from step 1.** If both copies are current, it is a defect in `revisions.py`. Reproduce it in
  `tests/test_compare_publications.py` with synthetic rows before fixing it.
