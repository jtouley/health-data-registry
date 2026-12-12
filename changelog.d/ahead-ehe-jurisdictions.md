### Added

- Source `ahead_ehe_jurisdictions`: AHEAD's six Ending the HIV Epidemic indicators (new diagnoses, estimated
  incidence, knowledge of status, linkage to care, viral suppression and PrEP coverage) for the 48 EHE counties,
  the District of Columbia and San Juan Municipio from 2017, including Wayne County, Michigan. Read from the
  "Jurisdiction totals" sheet of the same AHEAD workbook as `ahead_ehe_indicators`, through the generic
  `https_file` type (config only), and read live from AHEAD for each answer, never stored or published, until the
  maintainer rules on the IQVIA-derived PrEP counts (#633). Each county is the place and its state only says which;
  a county is never added up to its state. PrEP coverage above 100% (New York County, 2021 to 2023) is kept as
  AHEAD published it, with a caveat that its count and its denominator are separate estimates. Fact model
  `fct_ahead_ehe_jurisdictions`, dbt unit tests, a synthetic fixture and a network check. Contract 0.1.0, draft.
