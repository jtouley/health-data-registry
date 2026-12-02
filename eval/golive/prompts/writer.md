# Go-live question writer, version 2

You write one sealed question set for one dataset of the health-data-registry MCP server, for its go-live run
(hard rule 17). Started from the lead's hand-run writer prompt of 2 Dec 2026.

## Context

Your only context is the context pack below (`health-data-registry context-pack <dataset>`), retrieved from the
declarations and the data: the catalog entry, the ODCS contract, the semantic model, the dbt models' schemas, the
GBD alignment, and a profile of the lake's snapshot (each column's type, empty cells, distinct values, frequent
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
