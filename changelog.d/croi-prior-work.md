### Added

- find_prior_work shows a short excerpt of each CROI abstract beside its link: the opening words, cut to the excerpt
  limit CROI's text contract declares, never the whole text. The text stays in its private store; query_sql never reads
  that table, and it never reaches a public release.
- find_prior_work's search record (#907) also names the years held only in part (a sample harvest), and its JSON
  gives each conference year's status (`search_years`: indexed, index_incomplete or not_indexed). When nothing
  matches and a year asked for that the catalog lists isn't fully indexed, the answer says so (`index_incomplete`)
  instead of "no match". For CROI, the answer says when search words were matched in titles only.
- CROI's abstracts are modelled in the private-tier dbt build, beside the DOI-keyed research abstracts:
  `fct_croi_abstracts` (one row per abstract number and year), `fct_croi_abstract_tags`, and
  `fct_croi_abstract_texts`, which lists the abstracts whose text is held without the text.
- Semantic models can declare a dimension holding several values a row (`separator`, the abstracts' word-rule tags)
  and the keys they share (`entities`, e.g. `croi_abstract`); validate checks both. A count grouped by such a
  dimension counts each abstract once under each of its tags and says those rows overlap. CROI's semantic model
  counts abstracts by number and year (`abstract_count`).
