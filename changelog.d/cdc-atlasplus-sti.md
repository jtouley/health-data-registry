### Added

- New source, draft (contract not yet reviewed): `cdc_atlasplus_sti`, CDC's NCHHSTP AtlasPlus STI data: reported
  chlamydia, gonorrhea and syphilis (primary and secondary, early non-primary non-secondary, unknown duration or
  late, and congenital) cases and CDC's own rates, 2000-2024, for the United States, every state, DC and five
  territories, by race/ethnicity, sex and age group and their crossings, read from AtlasPlus's data service in nine
  declared requests (ADR 0023). `get_series` answers by sex ("women"), race/ethnicity ("non-Hispanic Black",
  "Hispanic") and age group under CDC's own labels; every race group but Hispanic/Latino is non-Hispanic, as
  AtlasPlus's notes say. AtlasPlus's suppression code is kept on every row with its meaning. Congenital syphilis
  rates are per 100,000 live births. Mart `fct_cdc_atlasplus_sti`, generated from its model contract.
- Staging extension `codebook_decode`: decodes a publisher's integer codes by its own codebook records in the same
  load, matched on the code and its variable type. A code the codebook doesn't list keeps its code and a label that
  says so ("not in CDC's codebook of <date>: code <n>"), counted by a warning-level rule. The codebook's records
  stay in the raw layer; staging counts only the data rows it stages (`StagingStep.raw_rows_where`).
