### Added

- The hosted server answers from every source, including WHO, AHEAD, Michigan and Detroit. Until now it held those
  back until test questions had passed (ADR 0027). `HDR_SOURCES_OFF` switches a source off by name.
- WHO figures can be asked for by country name ("Kenya", "South Korea", "Türkiye"), not only by code, and answers
  show the name.
- A question about Detroit reads the Detroit Health Department's emergency department and COVID-19 figures.
- The WHO tuberculosis and HIV sources say which countries WHO leaves out (India has no tuberculosis row).

### Fixed

- Detroit's respiratory dashboard was refused in any week with nothing suppressed.
- A question about one source is no longer refused because the Census population file couldn't be read.
- A comparison of two places or years uses the publisher's own rates when the counts give no ratio.
