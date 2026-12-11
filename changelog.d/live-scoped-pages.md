### Added

- A live source whose pages are one place each (html_table `pages` with declared `places`) is read only for the
  places a question names: get_series, get_aligned_with_gbd, get_rate, compare_rates, get_trend, age_adjust and
  check_signal record their places, and a read in memory is reused only when it holds their pages (#593). A later
  page of the same answer, and a call that names no place (get_provenance, query_sql), use the read already held,
  and the read's notes name the places it holds.
