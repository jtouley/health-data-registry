### Changed

- The six live-only sources (WHO GHO TB and HIV, the three Detroit dashboards, the MDHHS measles map) declare their
  primary keys, so their staging models test one row per key (#509).
- The raw source contract lists the number-format field the xlsx adapter writes beside each sheet column (#517).
- The period mark a contract's `periodMarks` declares is generated once in the intermediate model
  (`<column>_period_mark`), and the STI annual mart's `year_status` reads it rather than repeating the footnote
  (#518).
- NCHS's provisional column may hold only `(provisional)` or nothing; any other value fails the load (#535).
- A generic series template can name the condition labels it serves, so STI state rates run only the matching
  rate for each infection (#537).
- The measles county semantic model is bumped for #288's partial sums (#541).
