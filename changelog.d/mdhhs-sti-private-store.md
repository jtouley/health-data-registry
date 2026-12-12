### Added

- `mdhhs_sti_county` is kept in its own private store, by the maintainer's decision of 11 Dec 2026 (#549):
  michigan.gov's terms forbid copying, and the maintainer, told so, decided to keep a private copy anyway. Never in
  a public release, the public lake or git; the terms are on every answer. `fill-private` and
  `.github/workflows/fill-private.yml` read MDHHS's pages a place at a time, 10 s a page (the catalog's
  `min_interval_s`), at night in US time, storing each place as soon as it is read, and upload the store to the
  source's private dataset. Every tool reads the store, locally or hosted, and runs the source's models over it in
  memory. A place the store doesn't hold yet, or every place when the store can't be reached, is read live for
  that answer only, and the answer says so; with no live read possible, the answer says so in plain words, with
  MDHHS's own page as the next step. Contract 0.2.0.
