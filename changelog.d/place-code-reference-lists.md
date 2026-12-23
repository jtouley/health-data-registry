### Added

- Place-code lists from WHO and the Census Bureau can be loaded so every source can key the same place. They
  are used only to key places, never as an answer of their own.
- The place list (`dim_place`) keeps every existing key and now also carries ISO alpha-3, ISO 3166-2, FIPS and
  WHO region, filled from those Census and WHO lists when they are loaded.
- Census Gazetteer files are not loaded as a separate list: ANSI already carries the codes dim_place uses to
  key places, and the national Gazetteer leaves out the Island Areas.
- Every source contract says how its place labels reach `dim_place`. A label with no match is queued for review
  and is never dropped or guessed.
