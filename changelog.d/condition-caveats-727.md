### Changed

- A catalog entry can keep a caveat to the condition it is about (`condition_caveats`, keyed by the condition a
  series answers; a key no series answers is refused when the registry loads). `get_series` and
  `get_aligned_with_gbd` carry it beside that condition's figures only. A legionellosis answer from NNDSS weekly no
  longer carries the three C. auris caveats, and a C. auris screening answer no longer carries the caveat about the
  2022 clinical restatement. `list_caveats`, `describe_dataset`, the hub dataset card and the Projects kit's card
  still list every caveat, with each condition's own after the general ones (a changed order on the next card).
