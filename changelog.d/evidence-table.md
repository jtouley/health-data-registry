### Added

- `evidence_table.py`: the record behind a structured abstract's numbers (#906). Each figure names its source rows
  or its calculation, its unit, period, place and case definition, whose interval it carries and the publisher's
  qualifiers, and each sentence names the figures it states. Calculated figures are recomputed from unrounded
  inputs. A review checklist lists, in plain words, a number linked to the wrong row, a dropped qualifier such as
  "provisional", a cause stated without its own evidence and a missing citation; only a reviewer's own sign-off
  marks a sentence signed off. After a source value, definition, period or place changes, it lists exactly which
  figures and sentences need review again. It is composed by the client and never stored by the server.
