### Added

- The access audit (#908) now lists every resource whose publisher terms, institutional reading, application
  policy and actual storage disagree first, for the maintainer to settle; it settles none. With `--lake` it also
  reads the lake's snapshot manifests as automated attempts, beside the fetch log, and names any manifest it can't
  read instead of stopping.
