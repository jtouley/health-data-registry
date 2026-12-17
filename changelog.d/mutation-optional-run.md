### Changed

- Mutation tests are an optional manual run that gates nothing (hard rule 13, the maintainer's decision of 12 Dec
  2026): `.github/workflows/mutation.yml` has no schedule and runs only by hand, `make check` no longer runs
  `make mutate`, and `scripts/mutation_nightly.py` loses its `gate` report.
