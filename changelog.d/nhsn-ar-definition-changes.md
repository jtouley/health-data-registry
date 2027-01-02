### Fixed

- Antimicrobial resistance from CDC's NHSN: trends, year-on-year comparisons, `get_series` and `query_sql` now say
  when CDC changed what a phenotype counts between the years read, in CDC's words. A trend across a change shows the
  trend within one definition beside it (#1271). If you compared years across 2020, 2021, 2022 or 2025, check the
  figures again.
