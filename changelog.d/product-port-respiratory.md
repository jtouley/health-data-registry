### Added

- A respiratory viruses data product (`contracts/products/respiratory_viruses.odps.yaml`) with its first port,
  `respnet_hospitalization_rates`: CDC RESP-NET's hospitalization rates per 100,000 for COVID-19, influenza and RSV,
  a view of every rate row of `fct_cdc_respnet`. No tool reads it yet; it is built and tested in every dbt build.
