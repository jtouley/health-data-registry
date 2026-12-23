### Added

- New source, draft (contract not yet reviewed): `cdc_nssp_ed_demographics`, CDC's National Syndromic Surveillance
  Program's weekly percent of US emergency department visits for COVID-19, influenza, RSV and the three combined, by
  age group, sex and race and ethnicity. `get_series` answers for one age group, sex or group under CDC's own labels
  (ask for emergency department visits, or name the source).
- New sources, draft: `cdc_nwss_measles`, `cdc_nwss_h5` and `cdc_nwss_mpox`, CDC's wastewater sample results for
  measles, avian influenza A(H5) and mpox by sampling site. Some results come from WastewaterSCAN under
  non-commercial terms, so these are read live from CDC and never published.
- New sources, draft: `cdc_covidnet_clinical` and `cdc_rsvnet_clinical`, the underlying conditions, likely reason for
  admission, demographic make-up and monthly rates of COVID-19 and RSV hospitalizations in COVID-NET and RSV-NET. The
  weekly and cumulative rates and outcome percents already in `cdc_respnet` are not loaded a second time.
- New source, draft: `cdc_nvsn_positivity`, CDC's New Vaccine Surveillance Network's weekly percent of enrolled
  children with acute respiratory illness positive for RSV, influenza, SARS-CoV-2 and six other viruses, by age group,
  since 2017. CDC's 12-month table of the same network repeats these all-ages percents and is not loaded.
- New source, draft: `cdc_nhsn_nursing_home_resp`, weekly COVID-19, influenza and RSV infections, hospitalizations
  and vaccination among nursing home residents from CDC's National Healthcare Safety Network, by state and nation.
- New source, draft: `cdc_nhsn_admission_levels`, weekly COVID-19, influenza and RSV hospital admission rates per
  100,000 with CDC's admission level (Very Low to Very High), as first reported and never revised. Plain admission
  questions still go to the revised figures in `cdc_nhsn_hrd`.
- A published trend now says so when it was fitted through several figures for one period (several groups or
  sampling sites).
