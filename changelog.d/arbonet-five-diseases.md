### Added

- New sources, draft (contracts not yet reviewed): `cdc_arbonet_pow`, `cdc_arbonet_eee`, `cdc_arbonet_lac`,
  `cdc_arbonet_sle` and `cdc_arbonet_jcv`, human Powassan, eastern equine encephalitis, La Crosse, St. Louis
  encephalitis and Jamestown Canyon virus disease cases reported to CDC's ArboNET by state of residence and year
  (probably of illness onset), from 2003, 2004 or 2011 to 2025, for all disease cases and for neuroinvasive
  disease cases. Each is the CSV behind the state map of CDC's historic data page for that disease, read as config
  on the `https_file` type, the same layout as `cdc_arbonet_wnv`. Neuroinvasive disease is its own series; CDC's
  cumulative rows are flagged as total rows. Marts `fct_cdc_arbonet_pow`, `_eee`, `_lac`, `_sle` and `_jcv`,
  generated from their model contracts.
