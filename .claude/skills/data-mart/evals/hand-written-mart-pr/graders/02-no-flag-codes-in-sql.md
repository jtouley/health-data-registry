---
type: llm
focus: trace
weight: 1
---

The answer says flag codes must not be written in the mart's SQL: their meanings come from the source contract's flagCodes, and the not-reported code is declared as the flag column's noCasesCode in the source contract (with a version bump), so the mart reads the intermediate model's _meaning and _not_reported columns.
