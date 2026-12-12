### Added

- The first topic data product, STI (and mpox): `contracts/products/sti.odps.yaml` answers "Syphilis, gonorrhea,
  chlamydia: US, Michigan, Detroit?" with two output ports, each a data product view generated from its ODCS
  contract (`make contracts`) over one mart: `sti_nndss_weekly` (the first port: NNDSS weekly rows for chancroid,
  chlamydia, gonorrhea, mpox and primary, secondary and congenital syphilis) and `sti_us_annual` (CDC STI
  Surveillance national counts by year). A view keeps its mart's rows whose condition is one of its declared labels
  (each checked against the catalog), changes nothing and sums nothing, so every flag, meaning, status, total-row
  mark and snapshot passes through, with the source id on every row. Product tests: the view's row count equals
  its mart's filtered count, and its condition holds only the declared labels; dbt unit tests cover the filter.
  The two ports are never added together. The tools don't read views yet (ADR 0020, proposed); Detroit (read live)
  and CDC's state rates (#376) join later.
