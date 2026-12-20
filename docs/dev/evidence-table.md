# Evidence table

The evidence table links every number in one structured abstract to the result it came from, and every result to
its source rows or its calculation (#906). This page covers the first slice: the table's shape and its checks, in
`src/health_data_registry/evidence.py`. Assembling the abstract and the helper that walks a physician through it
come in a later slice.

## Where it lives

The client keeps the table in its own workspace, beside the study manifest it draws on
([study-manifest.md](study-manifest.md)). The MCP server stores none of it and adds no tool for it: nothing is
uploaded, and the checks are plain functions over the table the client holds (hard rule 4).

## What it holds

A **result** is one number:

| Field | What it records |
|---|---|
| `id`, `label` | A short key, and the result in words ("Clinical C. auris cases, Michigan, 2023, in the finalized annual table") |
| `kind` | `source_value` (read from a source row), or a calculation: `difference`, `ratio` or `rate` |
| `value`, `places`, `display` | The exact value as text, before rounding; how many decimal places are shown; the shown figure (`10,037,261`, `0.33`) |
| `units`, `period`, `place`, `population` | What the number counts, when, where and among whom |
| `sources` | For a source value, the rows it came from: the study manifest's digest, the row's key and the column |
| `inputs`, `per`, `formula` | For a calculation, the results it is calculated from, in order (a difference is the first minus the second; a ratio the first over the second; a rate the first over the second times `per`) and the formula in words |
| `qualifiers` | The source's own flags the sentence must carry, such as `provisional` or `suppressed` |
| `uncertainty` | `kind`: `none`, `publisher` (published by the source) or `analyst` (calculated here, with its `method`); `lower`, `upper` and `level` (95 unless given) |

A **claim** is one sentence of the abstract: `id`, `section`, `kind` (`fact` or `interpretation`; a claim with no
kind, or another kind, is read as an interpretation), `results` (the results it rests on), `text`, `support` (for an
interpretation, the evidence it cites), and `review` with `signed_off` for a person's sign-off (below). A field that
is null reads as empty.

## The checks

`check_results(table)` recomputes every calculated result from its inputs at full precision, before any
rounding. The stored value must be the exact result, or the exact result kept to more places than the shown
figure; a value stored already rounded is a `recompute_mismatch`. Every shown figure must round, half up, to its
`places` (or, with none given, the places its display has) from the exact result for a calculation and from the
value for a source value, so a figure rounded twice is a `rounding_mismatch`. A result with no value
(`missing_value`), a calculation with a missing input (`missing_input`) or of a kind the checks can't redo
(`unknown_calculation`), and two results under one id (`duplicate_result`; only the first is read) are named for a
person to fix.

`review(table)` reads each claim:

| Code | What the checks found |
|---|---|
| `wrong_row` | A number in the sentence is another result's figure, not one the sentence is linked to |
| `unlinked_number` | A number in the sentence matches no result |
| `qualifier_dropped` | A result the sentence rests on, directly or through a calculation, is marked `provisional`, `suppressed` or the like, and the sentence doesn't say so |
| `missing_citation` | The sentence links no result, or a result it rests on (directly or through a calculation) names no source row |
| `unknown_result` | The sentence links a result the table doesn't hold |
| `unsupported_interpretation` | An interpretation (a cause, an explanation) cites no evidence of its own |
| any result check | A result the sentence rests on failed `check_results` |

A number in the sentence may be the shown figure or exact value of a linked result or of a figure it is calculated
from ("33 cases among 10,037,261 residents"), its interval's bounds or level, or a number that only names it: a year
of its period, or the `100,000` of "per 100,000". A difference may be said either way round ("3 fewer" for −3). The
checks read 30, −3, 0.33, .45 and 10,037,261; a digit inside a word, such as H5N1, is not a number.

Each claim gets one status:

- `incomplete`: the checks found something to fix;
- `supported`: every number matches a linked result and the checks found nothing to fix. It still needs a
  person's sign-off;
- `needs_human_review`: an interpretation with cited evidence and nothing to fix. The checks can't judge a cause,
  so it is never `supported`;
- `human_verified`: a person signed it off and the checks have found nothing since. A sign-off is recorded as
  `review: human_verified` with `signed_off` set to `sign_off(claim)`, a fingerprint of the claim's exact wording,
  links, evidence and kind. It counts only while the claim still matches: reworded, the claim falls back to
  `supported` or `needs_human_review`, and `said` says the sign-off was for an earlier wording. A sign-off never
  hides a problem found later either: the claim is `incomplete` again.

`items` lists each finding as a `code` and a plain sentence, `say`; `said` sums the claim up in one sentence a
physician can read. Codes are for programs and never appear in `say` or `said`, and a missing figure is said in
words, never as an empty value.

`affected(before, after)` says what to review again after a change: every result that changed (a value, a
qualifier, a population, a period or a place), every result calculated from one, and every claim that rests on any
of them or whose own text or links changed.

`uncertainty_words(result)` says whose interval it is: "95% interval published by the source: 0.2 to 0.5", "95%
interval calculated here (exact Poisson): 0.23 to 0.46", or "no interval was supplied".

## Limits

The checks read numbers written as digits, not as words ("three"). They know an interpretation by the claim's
`kind`, not by its wording: a causal sentence marked `fact` is checked only for its numbers. Both are for a person
to catch, and the `supported` status says so.

## Worked example

`tests/test_evidence.py` holds a synthetic example: one count published twice (the last weekly table's 30,
provisional, and the finalized annual table's 33), their difference (3), and a crude rate per 100,000 with its
denominator (0.328775, shown as 0.33, with an interval calculated here). Its tests show each finding above.
