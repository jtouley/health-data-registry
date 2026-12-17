### Changed

- NNDSS weekly C. auris answers now say what each year's count holds: confirmed and probable clinical cases through
  2022, confirmed cases only from 2023 under CDC's 2023 case definition (CSTE 22-ID-05). `get_series` and
  `get_aligned_with_gbd` fill each row's `case_status` (and, from 2023, `case_definition`) by its year, and an answer
  spanning 2022 and 2023 says the years are not one series. The 2022 figure printed in the 2023 table says CDC
  doesn't state which status it counts. A C. auris trend is split at 2023 (#299).
- The NNDSS weekly contract (0.6.0) names how CDC assigns a case to a reporting area (the jurisdiction that sends
  it, by country of usual residence), quotes CDC's public-domain statement for the licence, and links the 2023
  C. auris case definition.
