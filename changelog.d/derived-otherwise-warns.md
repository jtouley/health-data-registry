### Added

- A model contract's `derivedBy` cases can declare `otherwiseWarns: true` when its `otherwise` is a fallback the
  publisher's labels should never reach. The generated mart then gets a warning test (`<model>_<column>_never_otherwise`)
  that no row takes it, so a new label shows up instead of passing the declared-values test. The row is kept, with its
  fallback. Every case and the `otherwise` must then be literal text, and no case may give the `otherwise`'s text.
  `fct_cms_hai_state` and `fct_cms_hai_national` (model contracts 0.2.0) declare it on `statistic`, whose
  fallback "not stated" would catch a Measure ID with a suffix other than SIR, CILOWER or CIUPPER (#643).
