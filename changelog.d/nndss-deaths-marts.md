### Changed

- The NNDSS data marts (`fct_cdc_nndss_weekly`, `fct_cdc_nndss_annual`, `fct_cdc_nndss_annual_tables`) and every
  product view built from them now carry a `counts_what` column that says `deaths` for CDC's mortality labels
  (declared in each source contract's `countsDeaths`) and `cases` for every other label (#1019). The NNDSS semantic
  models' count measure descriptions note that those labels count deaths, not cases. No row is dropped and no number
  changes.
