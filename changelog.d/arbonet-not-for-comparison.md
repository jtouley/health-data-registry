### Fixed

- Where a publisher advises against comparing places, comparing years or reading a trend with its figures, or urges
  care, `get_rate`, `compare_rates`, `get_trend`, `age_adjust` and `check_signal` now say so in one plain sentence
  with the publisher's own words, and still give the figure. Among others, this covers CDC's West Nile and other
  ArboNET counts, HIV figures for 2020 and preliminary years, flu-like illness, and Lyme disease from 2022 in
  its county table and the finalized annual tables. Where the
  publisher discourages putting certain years in a trend, the same trend without them is shown beside the first (#623).
