### Added

- `find_prior_work` answers from the conference abstract index instead of refusing "index not built" (#106). It
  searches IDWeek, SHEA Spring, APIC and ICID abstracts by condition, topic or tag, the data set used (e.g. GBD),
  place, conference and years, and returns title, conference, year, DOI link, our word-rule tags and each record's
  provenance. `count_by` counts them by conference, year or tag. Abstract text is returned only for CC BY or CC0
  abstracts, only when asked, with their authors, journal and licence. A conference or year the index doesn't hold is refused or noted in plain words
  with what it does hold, and is never counted as zero. Each source is read from its own private store, locally or
  on the hosted server, with a plain refusal naming the conference's page when the store can't be reached.
- A `record_count` measure kind and an `abstract_count` metric in each abstract source's semantic model, counting
  abstracts by DOI by conference, year or tag set.
