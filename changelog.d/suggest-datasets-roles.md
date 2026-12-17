### Added

- `suggest_datasets` has a new `role` column after `what_it_supports`, saying what each source adds to your
  question (#904). `direct` means it holds the figure you asked for. `supporting` means it is read beside a direct
  answer, such as the Census population that is the denominator of a crude rate, or a covariate. `context` means
  it is related but not the figure asked. `unknown` means the source doesn't yet say enough (its places, for
  example) to tell, and `none` means it doesn't answer. The columns before it are unchanged, so a reader that looks
  columns up by name keeps working; a question about papers or abstracts gets the column too.

### Fixed

- A C. auris question names the series it asked for: the clinical cases, or the screening (colonisation) cases,
  said to be screening detections rather than incidence, with the clinical figure beside them.
- A question about C. auris isolates or antifungal susceptibility no longer marks NNDSS case counts as able to
  answer it. They count cases in people, so they are shown as context.
- A crude-rate question names the Census population as the denominator. It says plainly when the ages the case
  counts cover aren't declared, and leaves out a population of other ages.
- A county question that only state figures can answer keeps the state source as context, with a note naming the
  missing county coverage and how to get the state's figure.
