### Fixed

- A catalog's `not_a_human_case_count` now applies to a series through its condition and through the condition
  label its filter pins, as well as through its label (#645). The catalogs key it by the publisher's condition
  label, and a series' label is often a longer description, so the declaration could miss: a rate from such
  counts is now labelled as not a rate of disease in people wherever the catalog says so. A published
  confidence limit carries its figure's note, and a series with both this and a contract's notIncidence gets both
  notes. No answer changes
  today: the sources whose declarations missed (`cdc_arln_cauris`, `cms_hai_state`, `cms_hai_national`) publish no
  count series that a rate is worked out from.
