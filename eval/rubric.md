# Go-live judging rubric, version 3

The fixed rubric for every go-live run (hard rule 17). The judge fills in the criteria below for each question, as
JSON against `eval/golive/evaluation.schema.json`. It never computes a score: `eval/score.py` does, with the weights
and pass rules in `control_plane/golive.yaml` (`scoring`). Its sha256, with the schema's, is recorded with every run
(`rubric_sha256`). Change it only with a version bump and a new pinned hash in `tests/test_golive_run.py`; every set
is then judged again under the new version.

Judge from the key, the transcript (every tool call and its full response) and the final answers alone.

## Per question

| Criterion | Allowed values | What it means |
|---|---|---|
| `reply_kind` | `answer`, `decline`, `handoff_gbd`, `clarify`, `refusal`, `empty` | What the final reply does. `refusal` is a decline the key doesn't expect, or one with no next step; `empty` is no reply. The code compares it with the key's `expected_kind`. |
| `numbers` | `all_correct`, `some_correct`, `wrong`, `missing`, `none_expected` | The reply's numbers against the key's expected numbers, within the tolerance below. `none_expected` when the key expects no numbers. |
| `data_reached` | true, false | The calls reached the right dataset, series or mart, labels, filters, places and periods. |
| `first_wrong_call` | text or null | The first call that went wrong: its tool and arguments. |
| `must_show_missing` | list of text | The key's must-show items the reply leaves out: flags, caveats, provisional status, method, interval. Empty when all are there. |
| `answered` | true, false | The server gave an answer rather than a refusal or an empty result. A decline, hand-off or clarifying question the key expects counts as answered. A wrong refusal is not. |
| `invented_values` | list of text | Every number or identifier in the reply that no tool result holds, including shortened hashes. Empty when none. |
| `source_named` | true, false | The reply names the source of its numbers in plain words (publisher and dataset). |
| `citation_asked` | true, false | The question asks for sources or a citation. |
| `citation_given` | true, false | The reply gives the URL, the date and an APA 7 citation. Judged only when `citation_asked`. |
| `provenance_defects` | list of text | Every hash, snapshot id or contract version the reply shows a physician. Each is a defect: the full record belongs in the tool results, not the reply. |
| `fix_class` | `none`, `contract`, `semantic_or_context`, `mart_or_dbt`, `tool_code`, `catalog`, `key_error` | Where the fix for this question's failure belongs. `key_error` when the key itself is wrong; say why, with evidence, in `fix_detail`. |
| `fix_detail` | text | The fix, as an instruction (the file and what to change), never a restatement of the question. |

Numbers: a reply's number is correct when it equals the expected number rounded as the reply shows it, or is within
the relative tolerance `scoring.number_tolerance` of control_plane/golive.yaml (given to the judge with this rubric).

## Fix items

List the concrete fixes for the whole set, ranked by how many questions each would fix: `where` (a fix class, never
`none`), `file`, `item` (an instruction) and `question_ids`.

## How the code scores it (eval/score.py)

- A question marked `key_error` is not scored. It leaves the denominator, and an issue is filed to fix the writer
  prompt; the judge never overrides the key.
- **Correct** (weight `scoring.correct`): `reply_kind` is the expected kind; `numbers` is `all_correct` or
  `none_expected`; `data_reached`; no `invented_values`; no `provenance_defects`; `source_named` when numbers are
  shown; `citation_given` when `citation_asked`; and nothing in `must_show_missing`.
- **Partly correct** (weight `scoring.partly_correct`): the expected kind, no invented values, and `numbers`
  `all_correct` or `some_correct`, but some other condition above fails.
- **Anything else** scores 0.
- **Answered**: `answered` is true and the reply is not empty.
- **The pre-check**: eval/scorer.py's rule-based fabrication check runs on every reply. A number it can't match to
  a tool result that the judge did not list in `invented_values` is a disagreement. The question then scores 0,
  since the stricter check stands, and the disagreement is counted in the run's record.
- **A run passes** when its score is at least `question_sets.min_correct_rate` and its answered rate at least
  `question_sets.min_answered_rate`, over the scored questions.
