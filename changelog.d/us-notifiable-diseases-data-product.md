### Added

- The US notifiable diseases data product: `contracts/products/us_notifiable_diseases.odps.yaml` answers "Cases of a
  reportable disease this week and year, by state?" with two generated data product views: `nndss_weekly_cases`
  (the first port: every row of the NNDSS weekly fact) and `nndss_annual_cases` (each label's year read at its last
  week with a number, labelled year-end, running total, incomplete or not published). The two are never added. CDC's finalized annual tables
  join when #374 merges.
