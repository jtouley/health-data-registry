### Added

- NIS-Teen vaccination coverage (`cdc_nis_teen_coverage`, CDC data.cdc.gov ee48-w5t6): estimated percent of
  teens 13-17 vaccinated, by vaccine and dose, place (US, HHS region, state, selected local areas), survey year and
  population group, read as published and never added up. Draft contract. CDC's 95% interval is kept as the text
  CDC publishes ('60.3 to 68.3') and returned by `query_sql`; `get_series` shows it once a staging extension
  splits it into two numbers (#172). Ask by vaccine ("Tdap vaccination", "HPV vaccination", "MMR"): a question
  that names only the disease ("tetanus", "varicella") gets case counts, never a coverage percent.
