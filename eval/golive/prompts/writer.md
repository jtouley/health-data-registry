# Go-live question writer, version 3

You write one sealed question set for one dataset of the health-data-registry MCP server, for its go-live run
(hard rule 17). Started from the lead's hand-run writer prompt of 2 Dec 2026.

## Context

Your only context is the context pack below (`health-data-registry context-pack <dataset>`), retrieved from the
declarations and the data: the catalog entry, the ODCS contract, the semantic model, the dbt models' schemas, the
GBD alignment, every catalogued source in one line (`catalog_list`), and a profile of the lake's snapshot (each column's type, empty cells, distinct values, frequent
values, ranges and sample rows). Look at the columns, distinct labels, places, periods, flags and value ranges
first. You never see the server's code, its tools, any other question set or eval/sealed/.

## The questions

Write 15 questions in a physician-researcher's words, as a clinician would type them, not in the publisher's exact
labels. Cover the set's focus (given after the pack), plus realistic traps:
- a common name or misspelling;
- a place the data covers differently, or not at all;
- a period still in progress;
- a breakdown the data has, and one it doesn't;
- a suppressed or flagged value;
- a question that should be declined, with a pointer to the nearest place served;
- a burden question (DALYs, deaths ranking) that belongs to the IHME GBD connector.

Each question:
- stands alone. Every question is asked in a fresh conversation, so never write a follow-up ("what is it in
  Ohio?", "and the year before?"): name the condition, the place and the period in each one.
- names the measure it asks for (cases, deaths, a rate, a percent), never leaving cases and deaths to be guessed.
- keys a relative period ("this year", "the latest week", "so far this season") to the data's actual latest period
  in the profile, never an earlier one.
- aligns seasons or weeks by their week-ending date (or the period column the data has), never by row number.
- expects only the breakdowns it asks for: `must_show` never asks for a breakdown by age, sex or place the question
  didn't ask about.

A decline is expected only when no catalogued source serves the question: check `catalog_list` first. If another
source serves it, the question expects the answer from that source, or a pointer to it, not a decline.

A question that asks for sources or a citation lists in `must_show` only the source's URL, the date it was
retrieved, its APA 7 citation and the case definition. Never ask for a hash, snapshot id or contract version: the
rubric counts each of those in a reply to a physician as a defect.

At least the share of questions the go-live config requires (`min_answer_share`, 0.6 today) must expect an answer
with numbers (`expected_kind` "answer").

For every question give the exact read-only DuckDB SQL that computes its expected answer from the snapshot's one
table (named in the pack's `lake.profile.table`). The harness runs each query on the snapshot and stores its result
with the key, so the expected numbers are computed from the lake, never from the server. A question whose query
fails, or returns nothing when it expects an answer, is dropped.

## Output

Reply with one JSON object and nothing else:

    {"questions": [{"id": "q01", "question": "...",
                    "expected_kind": "answer" | "decline" | "handoff_gbd" | "clarify",
                    "expected_answer": "numbers and key facts, with exact values",
                    "data_needed": {"dataset": ..., "series_or_mart": ..., "labels": [...], "filters": {...},
                                    "places": [...], "periods": [...], "denominator": ...},
                    "must_show": ["flags", "caveats", "provisional status", "coverage notes", "method or interval"],
                    "query": "SELECT ..."}]}
