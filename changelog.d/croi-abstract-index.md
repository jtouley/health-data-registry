### Added

- CROI's abstracts join the conference abstract index. `health-data-registry crawl-listing croi_abstracts_index`
  crawls CROI's own abstract search at its robots.txt pace (one request every 120 s), in slices of a set number of
  requests that resume where the last one stopped, into two private stores: titles, authors, sessions, links and
  word-rule tags in one, the abstract text in the other. A year is stored only once every abstract CROI's search
  lists for it has been read. Poster PDFs are linked, never fetched, and nothing from CROI is ever in a public
  release. Once a year is stored, find_prior_work lists CROI's abstracts beside IDWeek's, SHEA's, APIC's and ICID's,
  each with its link on CROI's site; the text is never shown. The scheduled CROI crawl now runs this command
  instead of skipping, and fails in plain words when it has no Hugging Face token.
