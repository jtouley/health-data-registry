### Fixed

- CDC NNDSS's pediatric influenza, pediatric COVID-19 and varicella mortality figures are now served as deaths, not
  cases (#471). `get_series` with measure "deaths" finds them, and `suggest_datasets` can offer NNDSS for a question
  about these deaths. Pediatric deaths are of children under 18 (CDC's case definitions), so a rate from them divides
  by the population of those ages where one is loaded, and says so when it can't; no all-ages GBD call is suggested
  beside them. A question about everyone's influenza or COVID-19 deaths still says NNDSS doesn't hold them. No
  published number changes.
