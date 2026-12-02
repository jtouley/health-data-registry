# The model contract and its generated mart

What `transform_gen.py` reads from `contracts/models/<model>.odcs.yaml` and what it writes. Read the code
(`mart_sql`, `mart_tests`, `conformed_dimensions`, `derived_columns`, `period_models`) when in doubt: this page
describes it as of the marts-a branch, and the code wins.

## Contents

- Which model contracts generate SQL
- Schema-level properties
- Columns: sourceField and derivedBy
- Period models and the MMWR calendar
- Conformed dimensions
- Generated tests
- When the generator can't express it
- Worked examples in the repo

## Which model contracts generate SQL

Every file in `contracts/models/` is parsed like a source contract (`registry.parse_contract`; it needs
`totalRows` and a `role` on each column too) and declares its `layer` once: `reference`, `intermediate`, `flag`
or `marts`. `make contracts` writes `transform/models/<layer>/<model>.yml` for each.

- **With `source`** (a catalogued dataset id): a generated mart. Its SQL and tests are written too. This is the
  only way a per-source mart is made.
- **Without `source`**: a cross-source model whose SQL is hand-written beside its generated schema, such as the
  MMWR calendar (`reference/mmwr_calendar.sql`) or a review queue in `flag/`. Not for a source's fact.

A model contract may not declare dbt-expectations (`type: custom`) checks; use library or sql quality rules.

## Schema-level properties (`schema[0].customProperties`)

| Property | Value | What it does |
|---|---|---|
| `layer` | `marts` | Where the model is written |
| `source` | a dataset id | The dataset whose `int_<id>` the mart reads |
| `sourceModel` | `int_<id>_by_<period>` | Read a generated period model instead of `int_<id>` (refused if it isn't one of the source's) |
| `calendar` | `{model: mmwr_calendar, joinOn: {<calendar column>: <input column>}}` | A left join to a reference model; a column reads it as `sourceField: calendar.<column>` |
| `candidateKey` | a list of columns | A one-row-per-key test at severity warn, until the source contract declares a key |
| `conformedDimensions` | see below | How the mart keys to place, condition and time |
| `totalRows` | the column, or `none` | As in any contract |
| `tableShape` | e.g. `surveillance_series` | As in the source contract |

## Columns: `sourceField` and `derivedBy`

Each property becomes one column: `"<sourceField or name>" as "<name>"`. The SQL selects every row of the input
model; nothing is filtered, grouped, joined away or summed.

A property with `derivedBy` is built from that declaration instead:

```yaml
derivedBy: {value: <value>}                       # one value on every row
derivedBy: {concat: [<column>, {text: " "}, ...]} # parts joined as text
derivedBy:                                        # the first matching case, else otherwise
  cases:
  - when: {column: <c>, filled: true}             # c is not null (false: c is null)
    then: <value>
  - when: {column: <c>, blank: true}              # c is null or only spaces
    then: <value>
  - when: {column: <c>, equals: <value>}          # c, edge spaces trimmed, is the value
    then: <value>
  - when: {column: <c>, below: <value>}           # c < value
    then: <value>
  otherwise: <value>
```

A value is a literal (text, number, true or false), a `{concat: ...}`, `{sourceContract: <property>.<key>}` (a
fact the source contract declares in its document-level customProperties, e.g.
`unreliableRule.threshold`), or `{catalog: <field>.<field>}` (a fact of the catalog entry; a one-item list reads
as its item). That is how a threshold or a label reaches the mart without being written in the model contract
twice or in code.

A `cases` derivation whose outcomes are all text gets an `accepted_values` test of exactly those labels.

Columns a mart should carry, from the intermediate model: `is_total_row`; for each flag column its value,
`<flag>_meaning` and `<flag>_not_reported`; `<col>_key`, `<col>_label` and `<col>_partial_note` where the contract
declares renames or partial places; published lower and upper bounds; the period grain and dates; and
`_snapshot_id` and `_raw_sha256` as `snapshot_id` and `raw_sha256` (hard rule 8). A `value_status`-style `cases`
column that says in words whether a value was published is the usual way to make an empty cell explicit.

## Period models and the MMWR calendar

A semantic measure of kind `running_count`, read by a metric with `aggregation: cumulative_latest` and an
`order_by` (NNDSS's year-to-date by MMWR week), makes `make contracts` write `int_<id>_by_<period>`: one row per
group and period, with the running total at the group's last `order_by` value that has a number, the value it is
from, the whole table's reach in the period, `period_complete`, the flag at that point with its meaning and
`_not_reported`, and, where the metric has `restated_by`, the next period's restatement beside it. When the period
and `order_by` grains are year and week, the MMWR calendar gives the period's dates and its number of weeks. A mart
reads it with `sourceModel`. Nothing is added across groups or weeks.

## Conformed dimensions

```yaml
- property: conformedDimensions
  value:
    place: {column: place_key, keyedBy: label_key}
    condition: {column: condition_key, keyedBy: label}
    time: {column: mmwr_year, grain: year}
```

Each of `place`, `condition` and `time` is `{column: <a mart column>, ...}` or `{none: <reason>}` (alone, with a
reason). `tests/test_model_completeness.py` requires every dataset's mart to declare it, with condition on the
catalog's condition column and time on the semantic model's time dimension (compared through the columns'
`sourceField`). `dim_place` (#223) and `dim_condition` (with the label crosswalk) will join on these columns;
`mmwr_calendar` exists now.

## Generated tests

- `<model>_rows_match_<input>`: the mart has exactly as many rows as its input model.
- `<model>_<column>_declared`: each all-text `cases` column gives only its declared labels.
- `<model>_candidate_key_holds` (warn), when `candidateKey` is declared.
- Plus the model's own quality rules and generated fill-rate checks, as for any contract.

## When the generator can't express it

Add the capability to `transform_gen.py`, general and with nothing about any source in it, with tests in
`tests/test_transform_gen.py`, in its own commit; then use it from the contract. Never write the mart's SQL by
hand, add a per-source file, or branch on a dataset id. If the change is large, say so in the PR and keep the
source's `dbt_models: pending` until it lands.

## Worked examples in the repo

- `contracts/models/fct_cdc_nrevss_positivity.odcs.yaml`: `calendar` join on the published Saturday,
  `sourceField: calendar.week_start`, and a `cases` column (`value_status`) saying whether a percent was published.
- `contracts/models/fct_cdc_nndss_annual.odcs.yaml`: `sourceModel` reading the generated period model, flag
  meanings and `_not_reported`, a restatement beside the year's own figure, `candidateKey`, and
  `conformedDimensions`.
- `transform/models/unit_tests/fct_cdc_nrevss_positivity.yml`: a unit test proving every row kept and a published
  0 kept as 0.
