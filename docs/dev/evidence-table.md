# Evidence table

A citation for a table doesn't show which row, denominator or release supports a sentence. A model can copy a
correct number and still attach the wrong case definition, place or interpretation. The evidence table traces each
number in a structured abstract to its source rows and its calculation, so a reviewer can follow one sentence back
to the publisher's figure in a fresh session (#906). This page covers the first slice: the record and its checks,
in `src/health_data_registry/evidence_table.py`. The abstract workflow that fills one in comes in a later slice of
#906.

## Where it lives

Like the [study manifest](study-manifest.md), an evidence table is composed in the client's own workspace from
answers the read-only tools already give. The MCP server never stores one, and no manuscript, patient detail or
peer-review comment reaches it. The annotated review copy (the table and its findings) stays apart from the clean
abstract text and from the technical supplement.

## What it holds

| Field | What it records |
|---|---|
| `schema`, `schema_version` | `hdr.evidence-table` and `0.1.0` |
| `rounding` | `half_up` or `half_even`: the rounding the author's journal uses, declared, never assumed |
| `results` | Each figure a sentence may use (below) |
| `claims` | Each sentence that states a number (below) |

A result has a stable `id` and:

- `unit`, `period`, `population` (the place or group) and `definition` (the case definition);
- `formula`: `source` (read from a table), `difference` (the later result, then the earlier) or `rate` (a count, a
  population and the multiplier, such as `100000`);
- for a source figure only, `value` (the publisher's exact figure as a decimal string, never a float) and `sources`
  (each `source_id`, `row` (the row's key columns and values), `column` and `release`);
- `shown`: the figure as the text displays it, at `precision` decimal places, with thousands separators;
- `interval`: `publisher` (as printed), `calculated` (computed here, with its `method`) or `none` (no bounds
  supplied); `interval_words` says which in plain words;
- `qualifiers`: the publisher's flags that a sentence must keep, each a `code` and the `phrase` the sentence must
  contain, such as `provisional`.

A claim has a stable `id`, its `text`, the `numbers` it states (each the `shown` text and the `result` it comes
from), its `citations`, and optionally a `cause` (the explanation `stated` and its own `evidence`) and a
`reviewer`'s sign-off.

## The checks

`recompute` works every calculated figure out from the unrounded values of its inputs, never from their shown,
rounded ones. For two percents of 10.26 and 10.14 shown to one decimal place, the difference is 0.1, not
10.3 − 10.1 = 0.2.

`review` lists what doesn't hold up. Each finding has the result or claim id, a short code for software and a plain
sentence for the reader:

| Code | What it finds |
|---|---|
| `shown_differs` | A result's shown figure isn't its recomputed value rounded |
| `number_not_in_text` | A claim links a number its sentence doesn't state |
| `wrong_result` | A sentence's number is linked to a result that shows another figure: a plausible number on the wrong row. The sentence names any result that does show it |
| `dropped_qualifier` | A sentence leaves out a qualifier its figures carry. A calculated figure carries its inputs' qualifiers: a difference of provisional counts is provisional |
| `unsupported_cause` | A sentence explains a change (for example, by reporting delays) with no evidence of its own; the numbers show what changed, not why |
| `missing_citation` | A sentence has no citation |

The checks describe missing support. They never decide whether a finding is scientifically true, and they never
remove a row or a result.

`status` keeps the checks apart from the person. A claim is `incomplete` while any finding stands on it or on a
figure it states. It is `checked` when the checks find nothing and no one has signed it yet, and `signed off` only
when a reviewer has. The checks never mark a claim signed off.

`changed(old, new)` lists the results and claims to review again after a source value, definition, period, place,
source row, formula, interval or qualifier changes. That is the changed results, every result built from one and
every claim that states any of them. Every other claim stays as it was.

## Versions

A table states `schema_version`, and `load` reads only `0.1.0`. A later version that adds a field raises the
version, so an older reader refuses it in plain words rather than skipping what it doesn't know.

Tests: `tests/test_evidence_table.py`, on one synthetic abstract (hard rule 5). It holds two printings of one
running total, their difference and a rate with its denominator.
