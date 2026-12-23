### Changed

- The NNDSS data marts (`fct_cdc_nndss_weekly`, `fct_cdc_nndss_annual`, `fct_cdc_nndss_annual_tables`) and every
  product view built from them now carry a `counts_what` column that says `deaths` for CDC's mortality conditions
  and `cases` for every other condition (#1019). The descriptions of the NNDSS count columns, and of the two
  all-condition data product ports, name the mortality conditions whose counts are deaths, so `describe_dataset`
  says so too. No row is dropped and no number changes.
