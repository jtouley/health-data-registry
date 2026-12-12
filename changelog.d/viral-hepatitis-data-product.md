### Added

- The viral hepatitis data product: `contracts/products/viral_hepatitis.odps.yaml` answers "Acute and chronic
  hepatitis A, B and C, and how many carry it?" with two generated data product views: `us_hepatitis_cases` (the
  first port: CDC HepTracker's reported cases by year and group; its death rows are left out, since a death is not
  a case) and `hepatitis_nndss_weekly` (NNDSS weekly rows for sixteen hepatitis labels, each its own series). No
  source on main yet says how many people carry hepatitis B or C; Detroit's hepatitis C joins once the live read
  runs views (#589).
