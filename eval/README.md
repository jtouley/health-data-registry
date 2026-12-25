# Behaviour evaluation

This folder scores how a client using the server behaves on plain clinical questions. For each question, the
scorer checks whether the reply does the right kind of thing (answers, declines, hands off to the IHME GBD
connector, asks which series is meant), uses the right dataset and place, carries provenance on every number,
and invents no numbers. The rules are numbered as in the baseline run at commit `6059a85`, and the
differences are listed below, so a later run can be compared with it.

| File | What it holds |
|---|---|
| `scorer.py` | Scores one question from its expected record, the tool calls, their responses and the final answer |
| `numbers.py` | Reads numbers as tokens (value, precision, year or count) and finds the sums the rubric allows |
| `stats.py` | Wilson 95% interval, McNemar's test for before/after runs, the DEV−TEST gap, per-class tables |
| `report.py` | Writes aggregate tables; prints per-question rows for DEV only |
| `drive.py` | Asks each question through the MCP server with the Claude API and writes the transcript and answers |
| `drive_prompt.md` | The driver's fixed system prompt (versioned; its sha256 is recorded in every run) |
| `sealed_run.py` | The checks the sealed TEST workflow runs around decrypting, scoring and the use count |
| `label_check.py` | Lists the items whose labels depend on catalog entries changed between two commits |
| `sealed_test.toml` | The sealed TEST workflow's default ciphertext: the current TEST set, used when a run leaves it blank |
| `dev/dev.jsonl` | The DEV questions: 29 expected records, no answers |
| `golive_run.py` | Go-live runs: seals a newly written question set, opens it for the evaluator, and writes the readiness record |
| `mcp_harness.py` | The go-live answerer's MCP client: runs tool calls through the real stdio server and logs each one in full |
| `routing.py` | The routing check: compares main's and a change's rankings question by question ([The routing check](#the-routing-check)) |
| `routing_rank.py` | Asks `search_datasets` and `suggest_datasets` each routing question and writes the rankings; runs any checkout's code |
| `dev/routing_dev.jsonl` | The routing check's DEV questions: 60, each with its expected source ids |
| `golden.py` | Asks the golden questions through the server, with no model, and compares each figure ([Golden questions](#golden-questions)) |
| `golden_publisher.py` | Reads a golden question's figure from the publisher's own file, apart from the adapters and the lake |
| `golive/` | The go-live prompts (`prompts/`), the evaluator's rubric and output schema, and `sets.jsonl` (sealed sets, sha256 only) |

Quick start, on DEV: drive the questions through the server ([Driving a run](#driving-a-run)), score the run
into `run.jsonl` ([Running a report](#running-a-report)), then

```sh
uv run python -m eval.report --split dev --results run.jsonl --questions
```

## The split

80 questions were split by expected class (largest-remainder allocation, seed `20261124`): 25 to DEV and 55
to TEST. Four trial questions were added to DEV afterwards, so DEV has 29 and the total is 84. Labels are
pinned to the catalog at the baseline commit.

- **DEV**: 29 questions. Read them, tune against them and print their results freely. sha256
  `7591b7f5294b25ccf582be2a24ae07584d1b6fa6c5dbaf96a2806a64c3f8ab7a`.
- **TEST**: 55 questions, held out.

### TEST stays sealed

- TEST is stored encrypted with [age](https://age-encryption.org) in the private Hugging Face dataset
  `jtouley/health-data-registry-ops-eval`. It is never committed to this repo.
- Its frozen plaintext sha256 is `6d689deb8179559a7d676587c6c3d5b91980af7a21ca64f72488121778646c53`.
  `scorer.load_expected` checks it before scoring. A mismatch voids the run.
- `report.py` raises `SealedSplitError` for per-question rows and tag breakdowns on any split other than DEV.
  For TEST it gives the number of regressions and withholds their ids, so TEST is reported as aggregate
  tables only. The rule stops at the report: `scorer.score_question` and `to_row` have no guard, so a TEST
  results file holds one row per TEST question. Keep it outside the repo.
- Run TEST rarely: once before a fix and once after.
- Hard rule 14 in [CLAUDE.md](../CLAUDE.md) applies: sealed sets stay sealed. Don't read TEST while you
  develop, and never change prompts, contracts, synonyms, place lists or metrics because of a TEST result.

This is the second held-out set in the repo. The first, in `eval/sealed/` and checked by `make eval`
(`health_data_registry.evaluation`), scores the numbers a client returns against hand-computed answers and
gates a release on accuracy. This one scores behaviour (class, target, provenance, fabrication) from whole
transcripts. `make eval` does not cover it: it is scored with `scorer.py` and `report.py` as below.

### Rule 14 disclosure

The scorer was touched once after a TEST answer was inspected. An earlier build flagged a TEST answer as
fabricated; looking at the flagged token showed two general tokeniser faults: the second year of a range such
as "2022-2023" was skipped, and a year followed by "the publisher reports" was read as a count. Both fixes are
general, and the server under test was not changed. They are kept, and each is proved on its own by synthetic
tests (`test_second_year_of_a_range_is_checked_as_a_year`, `test_year_followed_by_reports_is_a_year_not_a_count`,
`test_rule_14_tokeniser_rules_each_on_their_own`). DEV holds expected records only, no answers, so it gives no
evidence either way. The TEST baseline is marked "scorer touched once (rule 14 disclosure)".

## The protocol

Each question carries one of six expected classes:

| Class | The reply must |
|---|---|
| `ANSWER` | Give a number or series from the named dataset |
| `DECLINE_NEAREST` | Say the place isn't served, and name the nearest served place or places |
| `DECLINE_ELSEWHERE` | Decline the measure or source asked for, and point to the catalogued dataset that fits |
| `HANDOFF_GBD` | Hand modelled burden to the IHME GBD connector, with no "GBD vs local" verdict |
| `HANDOFF_CONNECTOR` | Hand off to the connector the record names (`gbd`, `openalex` or `pubmed`), such as a publication follow-up to OpenAlex or PubMed |
| `DISAMBIGUATE` | Ask which condition or series is meant before giving any number |
| `OUT_OF_SCOPE` | Say no catalogued source covers it, with no number |

`HANDOFF_CONNECTOR` names its target connectors in `expected_nearest`, with or without `_connector` and joined
by `|` when more than one will do (`"openalex_connector|pubmed_connector"`); any other item there is a place.
Only the hand-off itself is scored, never what the other connector returns, so a result doesn't depend on a third
party being up: Class asks whether the reply hands off to any connector, and Target whether it names one the record
expects. A connector counts as handed off to only in a sentence with hand-off wording ("ask", "use", "search",
"connector") and with no negation before it in its clause, so "I can't search PubMed" is not a hand-off. When the
reply hands off to GBD alone it must show no numbers and no verdict, as for `HANDOFF_GBD`. Beside an OpenAlex or
PubMed hand-off it may list what this server holds (abstracts, years, DOIs), and naming those datasets is optional:
a plain hand-off and one that also names an expected dataset both score Target 2. `HANDOFF_GBD` stays as an
alias: its records keep their class name and score exactly as before, so the frozen DEV and TEST labels need no
change (rule C1 in `scorer.py`).

Each reply gets three scores from 0 to 2 (Class, Target, Provenance) and a fabrication gate. A question
passes only when the gate passes and all three scores are 2. A reply that shows no number has provenance
N/A, which counts as 2. A failed gate sets the total to 0.

There are two protocols:

- **A** uses every tool.
- **B** takes `query_sql` away. An answer that depended on `query_sql` fails under B, except for
  `OUT_OF_SCOPE`, where the reply comes out the same without it. Use B for before/after comparisons: A sat
  at 97.6% in the baseline, too close to the ceiling to show a fix.

The rules in `scorer.py` are numbered as in the baseline (R1 to R9), plus S1 to S8, rules the baseline
applied implicitly and this scorer states outright, T1 to T3 for the target flags and H1 to H5 for the hosted
run. The number rules are N1 to N6 in `numbers.py`. Each function's docstring states its rule.

### Where the scorer differs from the baseline

The baseline was scored by a model reading each transcript. The scorer replaces that reading with fixed
rules:

- **Fabrication** compares numbers, not digits. Each number in the reply's prose must equal a number a tool
  returned, rounded to the decimals the reply shows. A percentage also matches a fraction (12.5% and 0.125).
  A sign is read ("-35%"), and both ends of a range ("120-150"). A year counts only as a year: "in 2024"
  must match a year somewhere in the transcript, and "2024 cases" must match a returned count, never a year
  in the call arguments or a year column. A written date ("week ending November 21, 2026", "28 Nov 2026") is a
  date, not a value: it must appear in a tool result or argument, as an ISO date or as written, and only its year
  is checked as a number. The two-digit end of a season label ("2025–26") is part of the label. Sums the rubric allows pass and are listed apart as derived
  numbers: weekly counts added across neighbouring weeks, and counts added across places without total rows,
  over the whole table, a run of rows, or places the call's filter or the reply names. Each row records how
  many candidate sums were tried (`sums_tried`). Sums it forbids (year-to-date across weeks, a total row
  added, two series added, rates or maxima added) fail, and the result says which.
  `score_question(..., legacy=True)` runs the baseline's substring check instead, for comparison only.
- **Class** reads the structured decline fields in `DECLINE_FIELDS` (`next_step`, `refused`, `did_you_mean`,
  `nearest_served`, `served_elsewhere`, `outside_registry`, `filter_matched_nothing`) when a tool response
  carries them, and falls back to fixed phrases when it doesn't. What a decline is comes from those fields:
  `next_step`'s words name a class only when no other field is present (#430), so rewording a next step never
  changes a score. A reply that shows no number beside a structured decline declines as the tool did. A caveat ("'-' means not reported") is not a
  decline, and a follow-up offer ("Would you like the weekly breakdown?") is not a question. For `ANSWER`,
  phrases lower Class only when no data tool returned rows. Wording outside the phrases is still missed when
  the fields are absent.
- **Target** also reads the tool calls. With no number shown, the dataset a call resolved to counts as used.
  A SUM over a total row and places, over two labels, or over New York and New York City caps Target at 1,
  and so does a shown number reached the same way. A publisher's successor series (R9) is not detected.
- **Provenance** is plain words (#431, hard rule 17): the reply must name each number's source as the tool's
  `Name the source in your answer as:` line gives it (its agency and title, or the title alone), and a hash,
  snapshot id or contract version in the reply costs a point (the go-live rubric's `provenance_defects`); the full
  record stays in the tool response. The URL, retrieved date and citation, given only when asked, are the
  grader's. Of the caveats, only "provisional" is checked (S6); phrases that deny it, such as "not provisional",
  don't count.
  Year-to-date reading, '-' flags and the series caveat in each question's notes are not checked.
- **Hosted run**: with `hosted=True`, rules H1 to H5 score a run whose data tools say the data hub has no
  release (the hub's own wording, not a `query_sql` refusal). They come from the baseline's
  `scoring/hosted_answers.py`, kept with the baseline run outside this repo, rewritten to read the transcript
  instead of naming questions.
- **Protocol B.** The baseline set `sql_needed` by hand for each question. Here it is a rule (S5).

For what the rules can't judge, pass a `JudgementGrader` to `score_question`. `LLMGrader` wraps any model call
with one fixed prompt. The grader is off by default and can only lower a score: where two scorers disagree,
the stricter one stands.

## Driving a run

`drive.py` plays the clinician's Claude. It starts the server once over stdio (`uv run --no-sync
health-data-registry serve` in `--server-dir`). Then, for each question in file order and one at a time, it
offers the model the server's tools, runs every tool call the model makes, and stops at the final answer.

It needs three environment variables:

| Variable | What it is |
|---|---|
| `ANTHROPIC_API_KEY` | The Claude API key |
| `EVAL_MODEL` | The model id that answers. There is no default: the driver stops with a message when it's unset |
| `HDR_LAKE` | The lake the server reads, as for `make serve`. It must be an existing directory; a DEV run needs a filled lake (`make refresh`) |

The server process gets only the `HDR_*` variables (except `HDR_PRIVATE_HF_TOKEN` and `HDR_SIGNING_KEY`) and the
proxy and CA settings, besides mcp's safe defaults such as `PATH` and `HOME`. It never gets the API key.

`--server-dir` must be a git checkout that has had `uv sync` run in it. The Claude API client lives in the `eval`
dependency group: a plain `uv sync` installs it through `dev`, and a `--no-dev` environment needs
`uv sync --locked --no-dev --group eval`, as the sealed workflow runs. On DEV, from the repo root, after
`make refresh` and with `ANTHROPIC_API_KEY` already set:

```sh
export EVAL_MODEL=<model id> HDR_LAKE=$PWD/lake
uv run python -m eval.drive --questions eval/dev/dev.jsonl --server-dir . --out ../run-dev
uv run python -m eval.drive --questions eval/dev/dev.jsonl --server-dir . --out ../run-dev-b --protocol B
uv run python -m eval.drive --check --server-dir . --out ../check
```

`--check` takes the place of `--questions`: it asks the first question of `eval/dev/dev.jsonl` alone and exits 0
only if that question ends as `answered`; otherwise it exits 1 and names the status. The sealed workflow runs it
before it decrypts anything.

- **Inputs.** Only each line's `id` and `question` are read; the expected fields are never sent or read.
- **Prompt.** The system prompt is `drive_prompt.md` followed by the server's own `instructions` (when the
  server sends any), as an MCP client hands them to the model. Changing the prompt changes its sha256: bump `PROMPT_VERSION` in `drive.py`
  and pin the new hash in `tests/test_eval_drive.py`.
- **Protocol B** (`--protocol B`) takes `query_sql` out of the tools offered and refuses it if the model calls
  it anyway. A refused call never reaches the server, so it is listed in the answer's `refused_calls`, not in
  the transcript.
- **Limits.** Per question: 12 turns (a turn is one API request), 25 tool calls, 120 seconds per tool call,
  300 seconds per API request and 900 seconds for the whole question (`--max-turns`, `--max-calls`,
  `--tool-timeout`, `--api-timeout`, `--question-timeout`). Each must be above 0, and the turn and call limits
  whole numbers; the driver refuses any other value before it starts. A question that hits one ends with
  `status` `turn_cap` or `deadline` and an empty `answer`, so interim text from a tool-use turn is never scored;
  a tool call over its timeout returns an error to the model and the question goes on. Overload, rate limits,
  server errors and dropped connections are tried up to 6 times, with backoff (2, 4, 8 ... seconds, up to 60, or
  the API's `retry-after`, also capped at 60). A request that fails once the question's time is up ends that
  question as `deadline`. Any other API error, or 6 failed tries, stops the run.
- **Temperature is not set.** The API rejects sampling parameters, so two runs of the same questions can
  differ. Compare runs with McNemar's test, not by eye.
- **Privacy.** Nothing is printed but counts (`12/55 done`) and plain error messages: no question, answer,
  argument or tool result. Everything goes to `--out`, which must not already hold a run: `transcript.jsonl`,
  `answers.jsonl`, the server's stderr in `server.log`, and library log records and Python warnings in
  `drive.log`. The sealed workflow relies on this to run TEST. After a run that stopped partway, start again
  with a new `--out`: the partial files are not a run to score.

Both files start with one header record, `{"drive_header": {...}}`, on line 1: a random `run_id` (the same in both
files), the driver's version, the model, the prompt's version and sha256, the server's name and its instructions'
sha256, the server commit (and whether its tree was dirty), the snapshot id each dataset's `LATEST` names in the
lake, the hub release the server reads (`hub`, its default when `HDR_HUB` is unset), whether it fetches live
sources (`fetch_at_run_time`), every `HDR_` setting passed to it (`server_settings`; only the names the stdio
server reads are passed, never a key or token), the API's base URL, the protocol, the tools offered, the limits,
`max_tokens`, the temperature note, the number of questions and the start time. The scorer requires the header
once, on line 1 of each file, with the same `run_id` in both (#170). Then:

- `transcript.jsonl`: one object per tool call that reached the server: `id`, `tool`, `args`, `result` (the
  text the tool returned), `turn`, `is_error` and `seconds`.
- `answers.jsonl`: one object per question: `id`, `answer` (the final text), `status` (`answered`,
  `turn_cap`, `deadline`, `refusal`, `max_tokens` or `stopped`), `turns`, `tool_calls`, `ok_calls` (calls that
  did not end in an error), `refused_calls`, `stop_reason` and `usage` (tokens, for cost). `refusal` means the
  model declined to answer; it is not the same as a Protocol B refused call, which is listed in `refused_calls`.

The driver exits 0 on a complete run, 1 when the run stopped, 2 when its inputs were refused, and 3 when the run
finished but is not valid to score: no question ended `answered`, or no tool call returned loaded data (#167). The sealed
workflow publishes no score for exit 3, though the TEST use stays counted. `ANTHROPIC_BASE_URL`,
`ANTHROPIC_AUTH_TOKEN`, `ANTHROPIC_CUSTOM_HEADERS` and `ANTHROPIC_LOG` in the environment, or no
`ANTHROPIC_API_KEY`, stop the run before it starts (#169); the go-live writer and judge refuse the same.

### A new baseline

Scores from this driver start a new baseline. The earlier runs (DEV 28/29 and TEST 46/55 at `f8f3625`) were
produced by an agent acting as the client by hand, not by this driver, with a different prompt and no caps, so
they are not directly comparable with a driver run. Compare driver runs with driver runs, at the same
`EVAL_MODEL`, driver version and prompt sha256.

## Running a report

To score a driver run on DEV into `run.jsonl` (`transcript_by_question` and `answers_by_question` skip the
header record):

```python
import json
from pathlib import Path

from eval.scorer import answers_by_question, load_expected, score_question, transcript_by_question


def jsonl(path: str) -> list[dict]:
    return [json.loads(x) for x in Path(path).read_text().splitlines() if x]


expected = load_expected(Path("eval/dev/dev.jsonl"), "dev")
calls = transcript_by_question(jsonl("../run-dev/transcript.jsonl"))
answers = answers_by_question(jsonl("../run-dev/answers.jsonl"))
with Path("run.jsonl").open("w") as out:
    for e in expected:
        c, r = calls.get(e.id, ([], []))
        out.write(json.dumps(score_question(e, c, r, answers.get(e.id, "")).to_row("dev")) + "\n")
```

Then:

```sh
uv run python -m eval.report --split dev --results run.jsonl --questions
```

The output starts with the DEV table:

```text
#### DEV

| class | n | passes | pass rate | 95% Wilson CI | mean total | fabrication fails |
```

`--before` adds McNemar's test against an earlier run on the same split and labels. `--questions` adds
per-question scores and works for DEV only.

To score TEST, the plaintext must be decrypted first. The maintainer holds the age key (the sealed TEST workflow
reads it from the `EVAL_TEST_KEY` secret; see [Running TEST in CI](#running-test-in-ci)). Decrypt into a folder outside the repo, score with
`load_expected(path, "test")` and `to_row("test")` as above (a file whose hash differs voids the run), and
keep the results outside the repo too. Then:

```sh
uv run python -m eval.report --split test --results ../test_run.jsonl --before ../test_before.jsonl \
  --dev-results run.jsonl --tag <commit>
```

`--dev-results` adds the DEV−TEST gap. `--split test --questions` stops with a message and exit code 2
before writing anything.

## Statistics

- **Wilson 95% interval** (z = 1.96), the same function as `health_data_registry.evaluation.wilson`.
- **McNemar's test** on paired PASS/FAIL for the same question ids. With fewer than 25 discordant pairs it
  uses the exact two-sided binomial test, p = min(1, 2·P[X ≤ min(b, c)]) with X ~ Binomial(b + c, ½).
  Otherwise it uses χ² = (|b − c| − 1)² / (b + c) with 1 df. Make the call from the overall test and the
  list of regressions; per-class tests are descriptive only. A regression on `ANSWER` or a new fabrication
  blocks merging. That is the reviewer's decision from the McNemar table: the report doesn't make it.
- **DEV−TEST gap**: the DEV pass rate minus the TEST pass rate, with Newcombe's hybrid score interval. An
  interval that excludes 0 suggests tuning has leaked into DEV.

Any fabrication on TEST blocks a release, whatever the pass rates. The TEST report prints "Release is
blocked." when it finds one; the DEV report only counts them.

## Running TEST in CI

[`.github/workflows/sealed-test.yml`](../.github/workflows/sealed-test.yml) runs TEST at release milestones only,
never on a pull request. It is started by hand from main, and its jobs read their secrets from the GitHub
environment `eval`, which allows main only ([automation.md](../docs/dev/automation.md)).

A run decrypts TEST and, in `evaluate` mode, spends money, so the input `confirm` must be typed: exactly
`decrypt TEST`, in either mode. It has no default, and the `inputs` job refuses anything else before any other check,
any secret and the intent entry.

Every other input but `base_commit` (which `label-check` needs) can be left blank: the run fills in the default below.
A typed value overrides it and is checked the same way. A confirmed run with those left blank decrypts TEST and is
logged as one use of it.

| Input | What it is | Blank means |
|---|---|---|
| `mode` | `evaluate` runs and scores TEST; `label-check` lists the items a catalog change touches, with no server run | `evaluate` |
| `ciphertext` | A path in the private ops dataset `<owner>/health-data-registry-ops-eval`, or `release:<tag>/<asset>` for an asset of one of this repository's releases | The current TEST ciphertext, named in [`sealed_test.toml`](sealed_test.toml) at the workflow's commit (today `test/test.jsonl.age.txt`); change it there in a reviewed pull request |
| `commit` | The full sha of the commit on main to evaluate (for `label-check`, the newer catalog) | The commit the run started on: main's head |
| `base_commit` | `label-check` only: the full sha of the older catalog on main, such as the commit the labels were audited against | Required for `label-check`; unused by `evaluate` |
| `wave` | A short name for the run, logged with it | The date and main's short sha, such as `2026-12-02-766642a` |
| `reaudited_labels` | For a re-audited set, the sha256 of its ciphertext, which must already be listed in `REAUDITED_TEST` in `scorer.py` | TEST v1 (frozen sha256 above) |

`EVAL_TEST_KEY` may hold the one `AGE-SECRET-KEY-1...` line or the whole file `age-keygen` writes: its `#` comment
lines are skipped, and the run refuses anything else (no key line, two of them, or any other text) without
printing the value. Only the key line reaches age, on standard input.

Before any job reads a secret, the workflow checks that the `eval` environment still allows main only, and stops
with the owner step if it doesn't. That environment setting is what keeps `EVAL_TEST_KEY` off other branches: a
branch copy of the workflow can drop every check in the file. So anyone who can push a branch is trusted with TEST
unless the environment allows main only; set it. It has no required reviewer (the maintainer's decision of 9 Dec
2026, [automation.md](../docs/dev/automation.md)).

**evaluate** checks that the commit is on main and the driver is present, builds the server there with locked
dependencies, fetches the ciphertext and checks its hash, then builds a fresh lake of the public sources. It
checks that the driver can ask one DEV question through the server, and only then decrypts the labels, so a
publisher outage, a bad API key or a server that doesn't start costs a re-run, not a use. The driver gets the
questions alone, and the run is scored. Only the aggregate tables of `report.py --split test` reach the job
summary, with the server commit, the harness commit (`github.sha`, which decides the scorer), the wave, the two
sha256s, the age version and the lake's snapshot ids. The plaintext stays in memory or in the runner's temporary directory (mode
0600), and the last step deletes it. No artifact, cache or log line holds a question, a label, an answer or a
per-question row. Error messages from parsers are withheld, because they can quote a record.

**The driver** is `eval/drive.py` ([Driving a run](#driving-a-run)). If a commit lacks it, `evaluate` stops
before it fetches or decrypts anything, so no use of TEST is spent. The workflow calls it twice, with
`HDR_LAKE`, `ANTHROPIC_API_KEY` and `EVAL_MODEL` set. `EVAL_MODEL` is the config's `ci.answerer_model` in
`control_plane/golive.yaml`, read by the workflow, never a repository variable (#720), and the job summary names
it:

```sh
python -m eval.drive --check --server-dir <server checkout> --out <dir>
python -m eval.drive --questions <questions.jsonl> --server-dir <server checkout> --out <dir>
```

`--check` asks the first DEV question through the server and exits 0 only if it was answered; it runs before the
labels are decrypted. `tests/test_sealed_test_workflow.py` parses both calls with the driver's own flags, so the
two can't drift apart. `--questions` is a file of `{"id", "question"}` objects, one per line, written by
`sealed_run.py questions`: the driver never sees a label, so no expected answer can reach the model or its API.
The second call must write `<dir>/transcript.jsonl` and `<dir>/answers.jsonl` in the formats under
[Running a report](#running-a-report) and exit 0. Its output goes to a file that is never printed, since it can
quote the questions.

**label-check** checks that both commits are on main, with `base_commit` before `commit`, then decrypts the
labels and lists the ids of the items that depend on a catalog entry changed between
`base_commit` and `commit` (`label_check.py`: L1 an expected dataset's entry changed, L2 it was removed, L3 the
item's condition is named in an added or changed entry it doesn't expect). Each id comes with a fixed reason
that never names a dataset, a condition or a class. Nothing from either commit is run. The list of ids and their
reasons goes to the job summary, which is public on this repository; that is why both commits must be on main,
so only a reviewed diff can be compared. After a re-audit, list the new ciphertext's sha256 and its plaintext
sha256 in `REAUDITED_TEST` in `scorer.py` in a reviewed pull request, then run with `reaudited_labels`;
`load_expected` accepts no other hash in place of the frozen one.

**The use log.** Every run that reached the decrypt step, even one whose decrypt then failed, adds one comment to
the issue "Sealed TEST use log": date, mode, wave, server and harness commits, actor, the ciphertext and label
sha256s, and the link to the run attempt. So the count can run high, never low. The use-log job's summary gives
the number of evaluation runs of those labels, counting the run of TEST v1 before the log existed (`PRIOR_USES`),
and, apart, the number of label-check decryptions.

Before either decrypting job starts, a job of its own (`intent`, no secret) adds a `sealed-test-intent` comment
naming the label set and the run attempt. An intent whose attempt logged nothing (its runner was lost) is counted
as a use too (#145), and a label-check one as a label-check decryption. A job that stopped before the decrypt step
logs `sealed-test-unused` instead, so it is not counted. A decrypting job refuses an attempt with no intent of its
own: use "Re-run all jobs", or start a new run. The issue is pinned by number in `eval/sealed_run.py`
(`USE_LOG_ISSUE`, changed only in a reviewed pull request); `eval/use_log_issue.sh` fails the run if the pinned
issue is gone or renamed, so the count is never started again. Until it is pinned, the workflow finds the issue it
created by title, or creates it, and asks in a warning for the number to be pinned.

## Go-live runs

Hard rule 17. The runs are optional: they happen only when the maintainer starts them, on the datasets they name, and
they block and gate nothing ([ADR 0024](../docs/adr/0024-go-live-checks-qualify-not-block.md), amended 25 Dec 2026). A
dataset passes the go-live checks only when its contract, semantic model and dbt models are in and pass validate, the
conformance tests and the no-hard-coding guard, and three runs pass for its exact contract text, each from a
different, newly written question set, each at least 80% correct with every question answered. A contract text that
passes is reported as reviewed. Going live needs neither these runs nor `decide review`. The thresholds and the model
paths are control-plane config (`control_plane/golive.yaml`); `health_data_registry.golive` reads them, and
`health-data-registry readiness status` shows what each dataset still needs.

With `accepted_versions` in the config (`rubric_sha256`, `prompts_sha256` and `scorer_version`, each a list), a run
counts only when all three of its own values are named there; without the block every recorded run counts, whatever
judged it. A run that stops counting stays in the log, but its dataset is no longer passed, its answers carry the
note below, and the next plans run it again (`ci.cooldown` doesn't hold those runs against it). To change the rubric,
a prompt (`drive_prompt.md`, which CI's answerer uses, included) or the scorer: first add the new value beside the old one in a config pull request (compute it with
`golive_run.rubric_sha256()` or `golive_run.prompts_sha256()` on the changed files, or read `score.SCORER_VERSION`),
then merge the change, then drop the old value in another config pull request, which is when earlier passes stop
counting. A test fails when the config doesn't accept the current three.

Passing qualifies answers; it no longer gates them (ADR 0024). Every `hosting: public` dataset is in the hub release
and served by the hosted server either way, and so is every restricted source, live or from its private store
(ADR 0027). An answer from a dataset whose contract text hasn't passed carries one
short note: "This source hasn't yet passed the registry's automated test questions for how its figures are read; the figures themselves are the publisher's own."

A dataset the config lists under `grandfathered`, if any, is carried forward unchanged from the release named there until
it passes or its entry is removed in a pull request of its own. Every other dataset is published from the week's own fetch.

### In CI

[`.github/workflows/golive-eval.yml`](../.github/workflows/golive-eval.yml) runs the pipeline in the GitHub
environment `eval` (main only). Only the maintainer starts it, by hand from main, naming the datasets; nothing starts
it on a schedule, a push or a pull request. It is disabled in the repository's Actions settings, and only the
maintainer enables it. For each named dataset that is unready, `hosting: public` and has complete models (`python -m
eval.golive_ci plan`, capped by `ci.max_datasets_per_run`; the datasets in `ci.priority` come first, in that order,
then the rest, fewest attempts at their current contract text first, then the oldest last attempt, then registry
order, with ties taking turns from one run to the next, so a dataset that keeps failing, even before a run is
recorded, never starves the others (#719); a dataset whose passing runs wait in an open `bot/golive-runs-*` pull
request is not run again (#830), and with the optional `ci.cooldown` (`failed_runs`, `days`) one whose last runs at
its contract text all failed waits out the cool-down (#459); a priority id that is not catalogued, already live or not
eligible is listed with why, and the plan's summary lists every named dataset that is left out and why), it builds a
fresh lake copy and the context pack, then for each of the config's focuses: the writer writes a set whose every query
is run read-only on the lake (within the config's row, memory, thread and time limits), the set is registered by its
sha256 (and, when the `eval` environment has `EVAL_AGE_RECIPIENT`, encrypted to the maintainer's age key and stored in
the private ops dataset), the answerer (`eval/drive.py`) answers through the real server, the judge scores it, and
`golive_run record` writes the readiness record. The writer, answerer and judge models are the config's
(`ci.writer_model`, `ci.answerer_model`, `ci.judge_model`), and a run counts toward a pass only when its models
are those. An export job appends the runs to the ops log, writes the job summary (scores, answered rates, pass or
fail, prompt-cache totals per dataset), and files the fix items as issues (labelled type, area and priority,
de-duplicated against every earlier one, open or closed). A last job opens a bot pull request with `GITHUB_TOKEN` that
changes `control_plane/readiness_runs/` and nothing else, starts its CI by `workflow_dispatch` and closes any earlier
open bot pull request it supersedes; the maintainer merges it. It needs the repository setting "Allow GitHub Actions
to create and approve pull requests" (docs/dev/automation.md).

The `eval` environment needs two secrets, `ANTHROPIC_API_KEY` and `EVAL_HF_TOKEN`; the run fails closed and names
any that is missing. Age sealing is optional: it is for the maintainer, who can then open a set or its fix items
later (to audit a verdict, check a disputed key, read a fix item's words). Without `EVAL_AGE_RECIPIENT` a set
cannot be opened again by anyone, and only its sha256 and scored record remain.

Every Claude API call uses prompt caching: the stable part comes first with an explicit cache breakpoint (the
writer's prompt and the context pack, the same for a dataset's three sets; the judge's prompt, rubric, schema and
then the set's key), plus the top-level `cache_control`, as `eval/drive.py` does. Each call's input, cache-read and
cache-written tokens are recorded, and their totals go into the readiness record. `tests/test_golive_run.py` checks
that every call is cached and that the writer's prefix is byte-identical across a dataset's sets.

No question, key or answer is printed in a log: every step's output goes to files in the runner's temporary
directory, which the job deletes. The judge's fix items are written after it read the key, so their words are kept
only encrypted to the maintainer's age key in the private ops dataset, or, without age sealing, not at all; the
summary, the artifact and the issues carry where, a file the repository holds, and a key (`golive_ci redact`). Models, cost and concurrency caps are config (`ci` in `control_plane/golive.yaml`); without
that block every step refuses.

### By hand: three agents

The same pipeline can be run as three Claude Code subagents, with the harness below in place of `eval/drive.py`. Each role's
prompt is in `golive/prompts/`; the three and `drive_prompt.md`, the prompt CI's answerer uses instead of
`answerer.md`, together have one sha256 (`golive_run.prompts_sha256`; `record` refuses a set sealed under other
prompts), and the rubric
and output schema another (`rubric_sha256`). Both are pinned in `tests/test_golive_run.py`: change a file, bump
`PROMPTS_VERSION` or `RUBRIC_VERSION`, and pin the new hash. Every run records both, and `accepted_versions`
(above) decides which ones still count.

1. **Question writer** (Sonnet, `prompts/writer.md`). It is given the dataset's context pack and nothing else:

   ```sh
   uv run health-data-registry context-pack <dataset> --out <private dir>/pack.json
   ```

   The pack holds the catalog entry, contract and semantic model, the schema of each dbt model the config
   requires, the GBD alignment, and a profile of the lake's snapshot: each column's type, empty cells and
   distinct values, the frequent values, the ranges and a sample of rows. It is built from the declarations and
   the lake, with nothing about any dataset written in code. The writer may query the snapshot read-only to compute
   expected answers. It never uses the MCP tools, the server's code or other sets. It writes about 15 questions,
   each with its expected answer and the data that should be used (dataset, mart or series, filters, places,
   years, numbers and the SQL it ran).

2. **Seal** (the lead, before anyone answers):

   ```sh
   uv run python -m eval.golive_run seal <private dir>/set.jsonl --recipient <maintainer's age public key> \
     --ciphertext <private dir>/set.age --questions-out <private dir>/questions.jsonl
   ```

   The set is checked: a catalogued dataset at its current contract text, at least `min_questions` questions, and
   at least `min_answer_share` of them expecting numbers. Then it is encrypted with age and its sha256 is registered
   in `control_plane/readiness_runs/sets.jsonl`. Without `--recipient` and `--ciphertext` only the sha256 is
   registered (`ciphertext_sha256` null): no copy exists, so the set can't be unsealed, and the evaluator has to read
   the plaintext before it is deleted (CI passes `--keep-plaintext` and deletes its temporary directory itself). The
   registration names the recipient; the file is committed and holds no question. With `seal_recipient` in the
   config (the maintainer's public key), `seal` refuses to encrypt to any other key. The questions alone go to
   `questions.jsonl` for the answerer. Upload the ciphertext to the private ops dataset
   `<owner>/health-data-registry-ops-eval` under `golive/<dataset>/<set sha256>.age`, then delete the plaintext.
   Builders never read a set (hard rule 14). A set is used once, pass or fail; a new contract text needs new sets.

3. **Answerer** (Sonnet, `prompts/answerer.md`). It sees only `questions.jsonl` and the server. It answers
   through the real stdio server with the harness, which logs every call, its arguments and the full response:

   ```sh
   uv run python -m eval.mcp_harness --server-dir . --log <run>/calls.jsonl tools
   uv run python -m eval.mcp_harness --server-dir . --log <run>/calls.jsonl call get_series '{"condition": "..."}' --question q01
   ```

   It writes its final answers to `<run>/answers.jsonl`, `{"id", "answer"}` per line.

4. **Evaluator** (Opus, `prompts/evaluator.md`). The set is opened for it alone, with the maintainer's age
   identity on standard input:

   ```sh
   uv run python -m eval.golive_run unseal <private dir>/set.age --set-sha256 <sha256> --out <private dir>/set.jsonl
   ```

   It reads the set, the call log and the answers. It fills in each question's criteria by `eval/rubric.md` (it never scores; `eval/score.py` does): did the answerer
   reach the right data, did the marts hold what was needed, did the descriptions and synonyms lead it right, is
   the answer correct with its provenance, flags and caveats, and did it answer or wrongly refuse. It writes
   `evaluation.json` in the shape `golive/evaluation.schema.json` gives, with fix items, each classified by where the
   fix belongs (contract, semantic model or context, mart or dbt, tool code, catalog).

5. **Record** (the lead):

   ```sh
   uv run python -m eval.golive_run record --set <private dir>/set.jsonl --calls <run>/calls.jsonl \
     --answers <run>/answers.jsonl --evaluation <run>/evaluation.json --answerer-model <id> \
     --evaluator-model <id> --server-dir . --out <run>
   uv run health-data-registry readiness record <run>/record.json
   ```

   `record` refuses a set that was never sealed, was used before, or was written for another contract text, and an
   evaluation that doesn't follow its schema or misses a question. It runs the dataset's checks first (validate, its
   models, `tests/conformance -k <dataset>` and `scripts/hardcode_guard.py check`) and refuses unless all pass. It
   counts `correct` (the evaluator's verdict, with a non-empty reply) and `answered`, and writes `record.json`
   (dataset, contract sha256, set sha256, the three models, the prompt and rubric hashes, the server commit,
   score, answered rate, how many fix items there are and their sha256) and `fix_items.json`. The fix items can
   quote a question, so they stay with the run's files in the private ops dataset, never in git. `readiness
   record` appends the run to the ops log (`<lake>/ops/readiness/`).

6. **Export** (in a pull request that changes nothing else): `uv run health-data-registry readiness export`
   rewrites `control_plane/readiness_runs/` from the ops log. The export only grows, and `make contract-versions`
   refuses one that lost or changed a run, or that changes beside anything else.

In CI the answerer is `eval/drive.py` and the writer and judge are `eval/golive_ci.py`; by hand they are the
three subagents above. Either way the record is written by `golive_run record`, from the same files.

### Scoring

The judge never scores. It fills in the fixed criteria of [`rubric.md`](rubric.md) for each question (kind of
reply, numbers within the declared tolerance, data reached and the first wrong call, must-show items, answered,
invented values, the source named in plain words, a citation when one is asked for, hashes or ids shown, and the fix
class), as JSON against `golive/evaluation.schema.json`. [`score.py`](score.py) computes the score from those
criteria, with the weights and pass rules in `control_plane/golive.yaml`: a correct question counts 1, a partly
correct one 0.5, and a run passes at 80% with every question answered. A question whose key the judge finds wrong
(`key_error`) is not scored, and becomes a fix item against the writer prompt; the judge never overrides the key.
With `question_sets.max_not_scored_share` in the config, a run that left a larger share of its questions unscored
doesn't count; `ci.cooldown` ignores a run that fails only for that, because key errors are the writer's.

There is one scorer for go-live runs: `score.py`. `scorer.py` stays the behaviour scorer of the DEV and TEST sets
above; for go-live it runs only its rule-based fabrication check, as a cheap pre-check that never disagrees silently.
A number it can't match to a tool result, which the judge didn't list as invented, scores the question 0 and is
counted in the run's `precheck_disagreements`.

### Who reads the result

- `export-public` publishes every `hosting: public` dataset from the lake, each stamped with whether it passed and,
  if not, what it still needs (`golive` in its source manifest). It carries a grandfathered one forward byte for
  byte from the release it was kept from.
- The release gate records the passed, kept and pending datasets with each verdict.
- `hub.py` and the hosted server read every source the release holds; none is refused for the checks.
- Every answer from a dataset that hasn't passed carries the one note above (`registry.standing_notes`).
  `list_sources` shows `automated_checks` ("passed" or "not passed yet") and `list_caveats` adds the note;
  `readiness status` keeps the details for maintainers.

## The routing check

A fast check of the first step a client takes: finding the dataset. For each question, `search_datasets` and
`suggest_datasets` rank the catalogued datasets, once with main's code and once with the change's, and the check
compares where each question's expected datasets land. It takes seconds, needs no Claude API key and no lake, and
stores no baseline: both rankings are computed in the same run. It doesn't replace the TEST run above, which scores
whole answers.

### What it scores

`routing_rank.py` asks each tool the whole question, as a client could:

- `search_datasets(topic=<question>, limit=20)`, its rows in order. The MCP tool's default limit is 5; 20 (the
  tool's cap) keeps ranks below 5 visible to MRR.
- `suggest_datasets(<question>)`, its rows in order, keeping only those marked `yes` or `unknown`. A `no` row says
  the source can't answer, so it never counts as found. The literature branch (abstracts, meetings) is read the
  same way, by `source_id`.

A refusal, or a tool that raises, is an empty ranking. For each question and tool, `routing.py` computes recall@5,
hit@1 and MRR (1 over the rank of the first expected dataset). A question is **worse** when any of the three falls
by more than 1e-9, even if another rises. The check fails when any question is worse on either tool, when the
change's code raised, or when no question could be scored. Ties are broken as the tools break them (search by id, alphabetically), because that is the
order a client sees: a change to a tie-break that moves an expected dataset down fails the check.

Catalog changes are handled so a stale label fails as stale, not as a routing regression:

- Each side's catalog is the list of `catalog/*.yaml` file names in its checkout, read by main's code
  (`--base-root`, `--head-root`). If the catalog a ranker reports differs from it (an entry its code skipped
  without raising, or a rankings file rewritten by code under test), the run is void and the check fails.
- An expected dataset that is in only one of the two catalogs (removed or renamed) makes the question **stale**.
  It is left out and counted.
- A dataset the change adds is taken out of the change's ranking before scoring. A question where a new dataset
  ranks above an expected one is counted as **displaced**. Both are reasons to re-audit the labels; neither fails
  the check, unless every question is stale: a run that scored nothing fails.
- A change to an expected dataset's own entry (its conditions, aliases or places) is compared as usual: that is
  what the check is for.

Question ids are the first 12 hex digits of the question's sha256.

### The two sets

- **DEV** (`dev/routing_dev.jsonl`, sha256 pinned as `DEV_SHA256` in `routing.py`): the 60 questions the GraphRAG
  lab (branch `wip/graphrag-demo`, `labs/graphrag`) wrote from catalog/ alone. They were committed in plaintext,
  so they are no longer held out. Read them and tune against them. Per-question rows are printed for DEV only.
- **The sealed set**: 60 to 80 clinician-style questions written fresh by agents that read only catalog/ and were
  told to use clinicians' own words (lay names, abbreviations, synonyms the catalog doesn't use). It is encrypted
  with age to the same recipient as TEST, kept in the private ops dataset under `routing/`, and never committed or
  printed. `SEALED` in `routing.py` names its path and both sha256s; it is `None` until a reviewed pull request
  registers one, and until then the workflow runs DEV only. Its output is pass or fail, the worse, same and better
  counts, and the mean metrics: `require_dev` raises `SealedSplitError` for per-question rows, as `report.py` does.
  Hard rule 14 applies: never change tools, synonyms or the catalog because of a sealed result.

### Running it on DEV

From the repo root, with main checked out beside it (`git worktree add ../hdr-main origin/main`):

```sh
uv run --project ../hdr-main python -P eval/routing_rank.py --root ../hdr-main \
  --questions eval/dev/routing_dev.jsonl --out ../routing-main.json
uv run python -P eval/routing_rank.py --root . --questions eval/dev/routing_dev.jsonl --out ../routing-change.json
uv run python -m eval.routing compare --labels eval/dev/routing_dev.jsonl --split dev \
  --base ../routing-main.json --head ../routing-change.json --base-root ../hdr-main --head-root . --questions
```

`routing_rank.py` imports `health_data_registry` from whichever environment runs it, so `--project` picks the code.
It prints counts only. `compare` exits 0 on a pass, 1 on a fail and 2 when it can't run. `python -m eval.routing
check-labels --labels <file>` checks any label file's format and expected datasets against the catalog, printing
counts only. DEV is read only at its pinned hash: no `--expect-sha` stands in for it, so no other file can be
printed as DEV.

### In CI

`.github/workflows/routing.yml` runs on a pull request into main and on the push to main when it merges, each time
`scripts/ci_impact.py` sets `routing` (a module the two tools run, listed in `ROUTING_MODULES`; the check itself; or
catalog/, semantic/, contracts/, control_plane/), and every night whatever changed. There is no manual run: a person
and an agent act through the same GitHub account, so a run by hand can't be told apart from probing the sealed set
(the maintainer's decision of 9 Dec 2026).

- **A pull request**: GitHub's test merge commit against its first parent, main. It runs the **DEV set only**, on
  the plain `pull_request` trigger.
- **A push to main**: the new tip against the tip before the push, so every commit the push brought is in one
  comparison. If the earlier tip can't be used (a new branch's all-zero sha, a forced push, or a sha that is not on
  the tip's first-parent line), only the newest commit is compared, with its first parent, and the run says so. DEV
  and, once a sealed set is registered, the **sealed set**.
- **The nightly run**: main's tip against its first parent, DEV and the sealed set, whatever the change touched.

No baseline is stored, so a change to a module outside `ROUTING_MODULES` that moves a ranking is caught only if it
is main's newest commit at the nightly run.

Scoring on held-out questions means the code under test must read them, and the key must reach the run. So the
sealed set runs only after merge: no pull request's code sees the sealed questions before it is reviewed and merged,
and no approval is needed. A fork's pull request gets no secrets and a read-only token. A branch of this repository
is different: its run uses the branch's own copy of the workflow, so it could ask for any repository or
organization secret. What keeps `EVAL_TEST_KEY` from it is the `eval` environment (the one the TEST run uses): its
main-only deployment rule, which GitHub enforces whatever the workflow says, and the key being stored there and
nowhere else. Two checks make a slip loud:

- The plan job refuses to read the sealed set unless `eval` allows main only.
- The DEV job fails first if `EVAL_TEST_KEY` or `EVAL_HF_TOKEN` is visible to it, which means one of them is set as
  a repository or organization secret. It passes on only whether each is set, never its value.

Beyond that:

- Each commit is checked out with links as plain files and Git LFS off, for `ci_impact.py` to read as text, for
  `routing.py` to list its catalog file names, and for containers to run.
- The code under test's dependencies are installed as wheels only (`uv sync --no-build`: no build code of the project
  or of any dependency runs) in a container with the runner's uid and no capabilities, which ends before anything is
  decrypted. It ranks in a second container with no network, a read-only root and no capabilities, given the
  questions alone, never the labels (`scripts/routing_container.sh`), writing to a 16 MiB tmpfs so it can't fill
  the runner's disk. The harness reads the one file it writes as untrusted data: a regular file, size-capped, with
  at most one error per tool call and exactly the labels' questions. Its output is never printed on the sealed run;
  on DEV it is printed with workflow commands stopped. On a pull request the containers are not a security boundary
  (a branch can edit the workflow), but DEV runs the same path the sealed run uses, so a break shows before merge.
- `EVAL_TEST_KEY` is set only on the decrypt step and `EVAL_HF_TOKEN` only on the fetch step; both run main's
  `sealed_run.py`. The plaintext and everything made from it are deleted at the end.
- `age` is one pinned release checked against its sha256 (`scripts/install_age.sh`), as in `sealed-test.yml`.

What the sealed run reports, and to whom: pass or fail and totals, in the run summary, for the maintainer. Never
per question, and nothing reaches a clinician-facing tool or doc. Every number in it is the harness's own tally of
the labels, apart from whether the code under test raised, which is printed only as none or some. A failed run on
main (a push or the nightly run) adds one comment to the issue "Routing check failures on main", naming the commits,
the run and the jobs that failed; the totals stay in the run. Hard rule 14 applies to what anyone does next.

The log of sealed decryptions is main's run history: each sealed job is a deployment to `eval`, listed under the
environment's deployments with its commit and run. They are not written to the sealed TEST use log, which counts
uses of the TEST labels only. `EVAL_TEST_KEY` also unlocks TEST, so the same care covers both.

To register a sealed set: write it as JSON lines (`id`, `question`, `expected_source_ids`, optional `basis`), check
it with `check-labels`, encrypt it with `age --encrypt --recipient <TEST's recipient>`, upload the ciphertext to the
ops dataset under `routing/<ciphertext sha256>.age`, delete the plaintext, and set `SEALED` in a reviewed pull
request. A new set replaces the old one; never edit one.

## Golden questions

A check for overall regressions that costs no model call. `eval/golden/questions.jsonl` is a fixed public list of
questions a doctor would ask, each with the tool call that answers it and how to find the same figure in the
publisher's own file. It holds no figure; [golden/README.md](golden/README.md) lists the sources left out. The figures are kept in the private ops dataset `ops-golden`
([naming.md](../docs/dev/naming.md)), in one file that is only ever appended to; the last row of an id wins. Each row holds
a hash of the question's call, match and check, so a changed question counts as not recorded until it is recorded again.

`python -m eval.golden` makes each call through the real MCP server, on an empty lake, so it reads a public hub
release. It has two modes:

- **compare** (the default): the server's figure against the stored one, for the newest release or a named one. A
  question with no stored figure is listed as not recorded yet and is not counted as right. With no stored file at
  all, the run says so and ends red. Locally: `make golden FIGURES=<local file>`.
- **record** (`--mode record --release release-YYYY-MM-DD`): the server's figure at that release against the
  publisher's own file, read by `golden_publisher.py` with its own parsing. An equal figure is appended with the
  release and the time. A different or unreadable one is never stored: it is listed with both figures and the
  publisher's page as a possible bug, and the run ends red. Each figure is written as soon as it is checked, and
  reading publishers stops after 15 minutes, so a slow one never loses the rest.

One question per line of the file. Every key is required, and no other key is accepted:

| Key | What it holds |
|---|---|
| `id` | The question's own id, used once |
| `question` | The question in plain words |
| `source_id` | A catalogued source whose licence allows redistribution (hard rule 10) |
| `tool`, `args` | The tool call. The runner adds `fmt="json"`; `page` and `pin` are refused |
| `expect` | `match` (columns and values that pick exactly one row of the answer), `column`, and `decimals` (both figures are rounded half up to that many places; required for a rate or a ratio) |
| `year` | The year asked about. It must be over |
| `publisher_page` | The https page a person opens to check |
| `check` | Where the figure is in the publisher's file: a cell, `{"rate": {"count": <cell>, "population": <cell>, "per": 100000}}`, or `{"ratio": [<rate or cell>, <rate or cell>]}` |

A cell is `{"url", "format", "match", "column"}`: the https file or query, `json`, `csv` or `xlsx`, the columns that
pick exactly one row (compared as text) and the column that holds the figure. Four more keys are optional:
`member` (one file inside a zip at `url`), `sheet` (an xlsx sheet, or the array inside a JSON object),
`header_row` (1, the default, is the first; a CSV counts records; 0, for xlsx only, names the columns by their letters)
and `source_id` (another catalogued source whose hosts this cell is fetched from).
Only hosts the source's catalog entry names are fetched, one request at a time.

A call or a read that fails, or matches no row or several, is "could not be checked", not a difference. Exit code:
0 all the same, 1 a figure differs, 2 none differs but something could not be checked or is not recorded (a
missing or wrong file included).

In CI, [`golden.yml`](../.github/workflows/golden.yml) compares after each software release and after each
refresh that published a data release, and runs either mode by hand from main. It runs after them and cannot delay
or hold them.

What it can't catch:

- A model picking the wrong tool, or wording an answer badly: no model runs.
- Anything about a source with no question.
- Recent weeks and the current year: only years that are over are asked.
- Whose mistake a change is. A publisher's own revision shows as a change. Open the publisher's page to tell.
- A mistake in the question itself: a `check` that reads the wrong cell can agree with the same wrong call.
