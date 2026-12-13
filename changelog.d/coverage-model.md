### Added

- Coverage is declared in the contracts and modelled in dbt (#223, #247). `suggest_datasets` can now say "yes, fits"
  for a place: NNDSS for its reporting areas (each state, DC, New York City, Puerto Rico and the other territories;
  New York State without New York City, said in the answer), Census population for every state and county, and the
  MDHHS measles dashboard for Michigan and its counties. Each declaration cites the publisher's own file or page.
  The EIP and RESP-NET catchments are declared as catchments with their places unknown, so they are never a fit for
  a whole state, and the conference abstract lists cover no place. A source that declares nothing stays "unknown".
- One list of place keys, `dim_place` (the United States, states, territories, counties, the cities reported
  apart from their states, ISO3 countries and WHO regions). The server's place names are read from it, and the
  registry refuses a contract whose coverage or `conformedDimensions` names a key that isn't there, or is
  malformed, when it loads. "The United States" is the nation as each publisher reports it; each source that
  declares it says what its national row includes (NNDSS's US RESIDENTS row leaves the territories to their own
  rows), and `suggest_datasets` names that scope. Puerto Rico and the other territories are their own places,
  related to the United States but never summed into it or taken out of it.
  The other names a place goes by in publishers' labels ("US RESIDENTS") and in questions ("New York State",
  "Washington DC") are declared in `dim_place` too, each with where it is read.
- dbt models: `coverage_declarations` (generated from the contracts), `dim_dataset_coverage` (SCD2 on the
  publisher's timeline, with when we learned each declaration), `fct_dataset_place_year_coverage`,
  `int_observed_places` and the `flag_coverage_mismatch` review queue, with tests that declared intervals don't
  overlap, that every declaration cites its basis, and that every place-year in a source's rows is declared.
