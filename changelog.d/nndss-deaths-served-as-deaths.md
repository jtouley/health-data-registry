### Fixed

- CDC NNDSS's pediatric influenza, pediatric COVID-19 and varicella mortality figures are now served as deaths, not
  cases (#471). `get_series` with measure "deaths" finds them, a rate worked out from them is a rate of deaths,
  and `suggest_datasets` can offer NNDSS for a question about these deaths. No published number changes.
