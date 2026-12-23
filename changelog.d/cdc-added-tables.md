### Added

- New source, draft (contract not yet reviewed): `cdc_nssp_ed_demographics`, CDC's National Syndromic Surveillance
  Program's weekly percent of US emergency department visits for COVID-19, influenza, RSV and the three combined, by
  age group, sex and race and ethnicity. `get_series` answers for one age group, sex or group under CDC's own labels
  (ask for emergency department visits, or name the source).
- New sources, draft: `cdc_nwss_measles`, `cdc_nwss_h5` and `cdc_nwss_mpox`, CDC's wastewater sample results for
  measles, avian influenza A(H5) and mpox by sampling site. Some results come from WastewaterSCAN under
  non-commercial terms, so these are read live from CDC and never published. They are too large to read whole, so
  each question reads only the states it names (and its years); a question naming no state is told to name one.
- New sources, draft: `cdc_covidnet_clinical` and `cdc_rsvnet_clinical`, the underlying conditions, likely reason for
  admission and demographic make-up of COVID-19 and RSV hospitalizations in COVID-NET and RSV-NET. Their monthly rates
  per 100,000 are loaded too, but no `get_series` answer reads them yet: `query_sql` does. The weekly and cumulative
  rates and outcome percents already in `cdc_respnet` are not loaded a second time.
- New source, draft: `cdc_nvsn_positivity`, CDC's New Vaccine Surveillance Network's weekly percent of enrolled
  children with acute respiratory illness positive for RSV, influenza, SARS-CoV-2 and six other viruses, by age group,
  since 2017. CDC's 12-month table of the same network repeats these all-ages percents and is not loaded.
- New source, draft: `cdc_nhsn_nursing_home_resp`, weekly COVID-19, influenza and RSV infections, hospitalizations
  and vaccination among nursing home residents from CDC's National Healthcare Safety Network, by state and nation.
- New source, draft: `cdc_nhsn_admission_levels`, weekly COVID-19, influenza and RSV hospital admission rates per
  100,000 with CDC's admission level (Very Low to Very High), as first reported and never revised. Plain admission
  questions still go to the revised figures in `cdc_nhsn_hrd`.

### Changed

- `get_trend` and `check_signal` never pick or combine figures that share a period (groups, sampling sites, units,
  clinical items): each series is fitted or checked on its own row and named, and where nothing tells two figures
  apart it says so instead. `get_rate` names each series too.
- A weekly trend is fitted over the latest 8 weeks, not the latest 8 rows.
- A long question takes no longer as sources are added: the breakdown words are read from it once.
