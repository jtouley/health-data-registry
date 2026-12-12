### Added

- New source, draft (contract not yet reviewed): `cdc_sti_state_rates`, rates of reported chlamydia, gonorrhea,
  primary and secondary syphilis and congenital syphilis for each state, DC and US territory, 2014-2023, from the
  data files of CDC's final STI Surveillance 2023 report. Congenital syphilis is per 100,000 live births and the
  others per 100,000 population; where CDC published no rate (`NA`) the row is kept with what the code means, never
  as a zero. Mart `fct_cdc_sti_state_rates`, generated from its model contract.
- The `https_file` adapter can read several files of one zip archive that share one header as one table
  (`zip_members`), each file's sha256 kept in the snapshot's manifest.
