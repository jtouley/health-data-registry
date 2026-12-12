### Changed

- A live read (WHO GHO and the other sources read per question, in memory) now runs its mart's own dbt tests too,
  as `make transform` runs them: the row count against intermediate, each status column's declared labels, each
  not-null column, and the warnings. A failed one is a plain-words caveat beside the answer; one that could not run
  keeps the source from answering, as a contract rule's does (#474). dbt's raw plugin refuses a live-only source's
  load that is not a synthetic fixture on the read as well as at `pin-build` (#475).
