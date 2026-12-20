### Fixed

- Figures arrived with nothing saying that something about them isn't yet confirmed. A source's open questions
  with its publisher (how a flag reads, what a jump between years means, which case definition a year uses)
  reached only describe_dataset and list_caveats. Every answer that returns figures from such a source now says
  how many questions about how its figures read are not yet confirmed, and that describe_dataset sets out each
  one: get_series, get_aligned_with_gbd, query_sql, the rate, comparison, trend, age-adjustment and signal tools,
  and the published-figure answers. The published-figure answers also carry every general caveat of the source,
  where before they kept only the first three (#289).
