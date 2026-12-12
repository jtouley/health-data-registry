### Added

- The tuberculosis data product: `contracts/products/tuberculosis.odps.yaml` answers "TB cases and rates, US to
  Detroit, and abroad?" with two generated data product views: `tb_nndss_weekly` (the first port: NNDSS weekly
  provisional TB cases) and `tb_us_reporting_areas` (CDC's verified annual TB cases and incidence rates by
  reporting area, 2023 and 2024). The two are never added. Detroit and WHO's estimates abroad (read live, never
  stored) join once the live read runs views (#589).
