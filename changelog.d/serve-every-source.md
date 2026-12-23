### Added

- The hosted server answers from every source, including WHO, AHEAD, Michigan and Detroit. Until now it held those
  back until test questions had passed (ADR 0027). `HDR_SOURCES_OFF` switches a source off by name.
- WHO figures can be asked for by country name ("Kenya", "South Korea", "Türkiye"), not only by code, and answers
  show the name.
- A question about Detroit reads the Detroit Health Department's emergency department and COVID-19 figures.
- The WHO tuberculosis and HIV sources say which countries WHO leaves out (India has no tuberculosis row).
- WHO's HIV estimates can be asked for by sex.

- `get_series` answers with the nearest figures held when it has no exact match: another source, the state for a city
  or county, everyone for a group, another measure or other years. The answer's notes say what differs. When no source
  here publishes the figure, a note says it may be a research gap and where to check first.
- Where a source publishes shares of 1, answers say them as percents too, and changes in percentage points.

### Fixed

- Detroit's respiratory dashboard was refused in any week with nothing suppressed.
- Detroit's yearly tuberculosis, syphilis, chlamydia and hepatitis C figures can be asked for as "Detroit"; until now
  the question found no rows.
- A county or city question suggests the GBD call for its state, the nearest place GBD has.
- An SQL answer says what each interval bound it reads is, such as the lower 95% bound of new infections.
- compare_rates compares one group (women, say) between two years or two places.
- The margin MDHHS prints beside each STI rate is shown, with a note that MDHHS doesn't say what it is.
- A change in Detroit's emergency visit shares, published as fractions, is no longer described as percentage points.
- Detroit's dashboards answer in about half the time, and a passing gateway error is tried again instead of failing.
- WHO doesn't say what level its HIV range is, so answers no longer call it a 95% interval as if WHO did.
- A WHO figure printed as "<0.01" is marked as a limit; until now it was shown as exactly 0.01.
- A question about one source is no longer refused because the Census population file couldn't be read.
- A comparison of two places or years uses the publisher's own rates when the counts give no ratio.
- `compare_rates` can set one week of a weekly series beside another (`week` and `other_week`).
- A dashboard that opens without its data is opened once more before the answer says it couldn't be read.
