### Added

- The four conference abstract indexes (APIC, ICID, IDWeek and SHEA) now have dbt models: staging and intermediate
  models for each, and two marts, `fct_research_abstracts` (one row per abstract, never its text) and
  `fct_research_abstract_tags` (one row per abstract and tag). They read each index's own private store and are
  built only when a build turns the private tier on, so none of their rows reaches a public release.
