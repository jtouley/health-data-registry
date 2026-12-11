### Fixed

- A publisher's flag column, and the meaning generated from it, no longer gets a dbt fill-rate warning
  (`<model>_<flag>_filled`, `not_all_empty`) when it is empty: an empty flag means the publisher flagged nothing (CMS's
  national HAI file, with no footnotes), a clean release, not a renamed field. The read path's fill-rate checks
  (`quality.fill_rate_rules`) already left flag columns out; staging, the generated marts and the data product views
  now match them (#644). Hand-written marts and marts that read a period model follow in #730.
