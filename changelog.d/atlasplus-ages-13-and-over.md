### Fixed

- CDC's AtlasPlus HIV counts (diagnoses, deaths, prevalence and AIDS, `cdc_atlasplus_hiv_historic`) now say they
  count persons aged 13 and over, so a rate computed from them is divided by the Census population of those ages
  where one is loaded, as the AHEAD counts are (#859). One age group's count (13-24) declares no such ages.
