### Added

- The HAI and AMR data product: `contracts/products/hai_amr.odps.yaml` answers "How common are C. diff, resistant
  organisms and C. auris?" with four generated data product views, each over one mart: `nhsn_percent_resistant`
  (the first port: NHSN percent resistant with CDC's 95% interval), `cdi_eip_annual` (EIP C. difficile cases and
  rates), `cauris_arln_resistance` (AR Lab Network antifungal testing of C. auris isolates) and
  `cauris_nndss_weekly` (NNDSS C. auris clinical and screening cases, each its own series). The four C. auris counts
  are never added; MuGSI and iSA join once their marts are generated.
