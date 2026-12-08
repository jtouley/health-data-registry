# Held-out routing questions (sealed)

**If you work on this lab's retrieval, do not open `questions.yaml`.** A question seen while tuning is no longer held
out (the repo's hard rule 14 applies the same way to `eval/sealed/`).

- Written by a fresh agent that read only `catalog/`: never this lab's code, its visible questions or its results.
- Every gold set checked by a second fresh agent that read only `catalog/` and the file. It changed no gold set
  and corrected one `basis`.
- Sealed by sha256 in `SEAL`. `eval_heldout.py` refuses to score a file that doesn't match, and prints and writes
  only aggregates and per-question metrics under opaque ids, never a question, gold set or ranking.
- The person who built the retrieval has seen only counts and the hash.

Changing the set means a new set made the same way, with a new seal, and a new baseline run of the baseline
commit: never an edit to this one.
