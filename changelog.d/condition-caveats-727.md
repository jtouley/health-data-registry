### Changed

- A catalog entry can keep a caveat to the condition it is about (`condition_caveats`, keyed by the condition's
  catalogued label). `get_series` and `get_aligned_with_gbd` carry it beside that condition's figures only, so a
  legionellosis answer from NNDSS weekly no longer carries the three C. auris caveats; `list_caveats`,
  `describe_dataset` and the dataset card still list every caveat. A key that isn't a catalogued label is refused
  when the catalog loads.
