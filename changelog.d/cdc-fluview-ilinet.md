### Added

- New source, draft (contract not yet reviewed): `cdc_fluview_ilinet`, CDC's outpatient influenza-like illness
  surveillance (ILINet) as FluView Interactive downloads it: each MMWR week's percent of outpatient visits for
  influenza-like illness (weighted by state population, and unweighted), visits for ILI in all and by age group,
  providers reporting and all visits, for the nation and HHS regions from 1997-98 and 55 states and jurisdictions from
  2010-11. The first source read by a declared POST (ADR 0021): three fixed bodies on `https_file`, one per place
  type, each asking for FluView's seasons 1997-98 to 2026-27; a new season is a reviewed catalog change. CDC's X is
  kept beside the empty number wherever it stands in place of one, never a zero, and what X means is an open
  question in the contract, as are empty cells. Caveats quote CDC that the percent's magnitude is not appropriate to
  compare between regions and seasons, and the 2021-22 change to the case definition. CDC gives a week only as its
  MMWR year and week number, so the staging extension `mmwr_week_ending` (#636) adds the Saturday that ends it by CDC's
  MMWR week rule beside the published values; get_series, get_trend and check_signal then read the weekly percent
  (by state or HHS region the unweighted percent; asked without a place, CDC's weighted percent for the United States
  as a whole, which asking for the United States by name doesn't reach yet). The national and HHS region rows are
  declared total rows, so a sum over the table never counts the same visits twice. Rules hold back a load that lost
  its state or HHS region rows or its by-place percent, and warn on every answer once the newest week is more than
  three weeks older than the load (the declared seasons end with 2026-27). The mart `fct_cdc_fluview_ilinet`,
  generated from its model contract, also carries each week's dates from the MMWR calendar and names the national
  row the United States beside CDC's X. ILI activity levels and census divisions are not fetched.
