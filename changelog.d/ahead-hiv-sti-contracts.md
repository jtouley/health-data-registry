### Changed

- The STI data product's national port `sti_us_annual` is back to one row per infection and year; rates by sex and
  syphilis cases by stage and sex are their own ports, `sti_us_rates_by_sex` and `sti_us_syphilis_stage_cases` (#820).
- A blank cell in CDC's STI data files is kept and reported, not a failed build; a file that loses a whole column
  still fails (#822).
- AHEAD's state PrEP coverage above 100% no longer counts as a failed data check (#682).
