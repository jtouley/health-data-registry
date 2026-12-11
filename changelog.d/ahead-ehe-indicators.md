### Added

- Source `ahead_ehe_indicators`: AHEAD's six Ending the HIV Epidemic indicators (new diagnoses, estimated
  incidence, knowledge of status, linkage to care, viral suppression and PrEP coverage) for every state, DC and
  Puerto Rico from 2017, read from the "State totals" sheet of AHEAD's "Download All Data" workbook on
  ahead-files.hiv.gov through the generic `https_file` type (config only). Every published figure comes with its
  denominator, its 95% interval and relative standard error where AHEAD gives them, and AHEAD's notes as caveats:
  2025 and 2026 preliminary, empty cells never zero, and CDC's advice not to cite specific PrEP coverage points.
  These are the EHE initiative's monitoring indicators from CDC's surveillance, not clinic or Ryan White data.
  AHEAD declares CC0, but its PrEP numerators come from IQVIA pharmacy data whose reuse terms aren't
  confirmed, so the source is read live from AHEAD for each answer and never stored or published until the
  maintainer decides. A completeness rule catches a change in the length of
  AHEAD's notes under the data. Fact model `fct_ahead_ehe_indicators`, dbt unit tests, synthetic fixtures and a
  network check. Contract 0.1.0, draft.
