### Added

- New source `cdc_covid_variants`: CDC's SARS-CoV-2 variant proportions (data.cdc.gov `jr58-6ysp`), the share of
  sequenced specimens each variant makes up, for the United States and HHS regions 1 to 10 (asked for as Region 1 to
  Region 10), with CDC's 95% intervals and reliability flags, from every CDC release since May 2021. Unweighted
  empiric 4-week estimates (CDC's current method), weighted 2-week and 1-week estimates (to June 2025 and May 2023)
  and Nowcast projections are separate series, never mixed, and answer only a question about variants, lineages or sequencing. Draft
  contract, semantic model, generated staging and intermediate models, and the fact `fct_cdc_covid_variants` on the
  MMWR calendar.
- A semantic metric may name the dimension holding a publisher's release (`newest_release`), for a table that
  publishes every earlier period again in each release: a series then reads each period from the newest release
  of its cell (every other dimension's value, over the whole table) and says which release that is; asking for one
  release, or grouping by release, reads it as it is. `newest_release_across` names dimensions the newest release is
  chosen across (CDC's variants, whose list changes between releases), so a variant a newer release no longer lists
  is never read from an older one. The release column must be a required date, timestamp or integer, and get_trend,
  compare_rates and get_rate say that periods may come from different releases.
- get_series reads a source whose only series are generic ones (`generic_series`) when asked for it by
  `source_id`, instead of saying it has no series.
