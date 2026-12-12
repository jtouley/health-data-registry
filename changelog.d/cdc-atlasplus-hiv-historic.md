### Added

- New source, draft (contract not yet reviewed): `cdc_atlasplus_hiv_historic`, CDC's AtlasPlus Historical Data
  Extract: national HIV surveillance and Medical Monitoring Project indicators, 2014-2024, by gender identity, age
  group, race/ethnicity and transmission category, the records CDC removed from AtlasPlus after January 20, 2025.
  CDC no longer updates the file, so the catalog marks it discontinued and pins its sha256. CDC's column 'Sex'
  holds gender identity in this file (Man, Woman, Transgender woman, Transgender man, Additional gender identity),
  and every answer by sex says so. Counts and CDC's own rates, percentages and scores are read as published;
  'Data not available' is kept beside every empty figure; overlapping age groups and all-groups rows are never
  added. Mart `fct_cdc_atlasplus_hiv_historic`, generated from its model contract, says per row whether CDC's
  figure is a rate per 100,000, a percentage or a median score.
- `get_series(sex="transgender women")` (and "transgender men") reads a publisher's own transgender woman or
  transgender man category.
