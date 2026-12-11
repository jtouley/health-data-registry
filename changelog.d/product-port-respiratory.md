### Added

- The first data product port: `respnet_hospitalization_rates`, the respiratory viruses product's first port ("How
  busy are COVID-19, flu and RSV, nationally and in Detroit?"). A dbt view over the RESP-NET fact that keeps its
  hospitalization-rate rows (rates per 100,000; the clinical-outcome percents stay in the fact), names each network's
  virus, and puts each weekly row on its MMWR year and week. Nothing is summed; flags, status, source id, snapshot id
  and raw sha256 stay on every row. Generated from its model contract like every mart: a product port names its
  `dataProduct`, reads its source's own fact (`sourceModel: fct_<source>`, whose contract must exist) as a view, and
  declares a `rowsWhere` that may read only the fact's columns and the source's own codes; its row-count test counts
  exactly the fact rows that meet it. A warning lists any weekly row that found no MMWR week. The ODPS product file
  declares the product (`dataProducts`) and the port (`dataProduct` on the port). No tool reads it yet (ADR 0020,
  proposed in PR #397).
