### Added

- Mart `fct_arbonet_state_annual`: every row of the six ArboNET facts (West Nile, Powassan, eastern equine
  encephalitis, La Crosse, St. Louis encephalitis and Jamestown Canyon virus disease) side by side, each with the
  source it came from, and what kind of place each state is (`place_level`: state for the 50 states and DC,
  territory for Puerto Rico, not stated for any other code, the postal code compared as CDC writes it), declared
  once for all six in the mart contract's `derivedBy`, whose labels are tested and whose `not stated` warns (#667).

### Changed

- The six ArboNET facts (`fct_cdc_arbonet_<x>`, model contracts 0.1.0 to 0.2.0) no longer carry `place_level`; it
  is read once in `fct_arbonet_state_annual`, so the 51-code state list and the Puerto Rico case can't drift apart
  between copies again (#667). No answer changes: nothing in the server read the facts' `place_level`. The six
  source contracts' open questions (0.1.0 to 0.1.1) now name the mart's `place_level`.
- A hand-written mart's schema now carries its contract's conformed dimensions and the tests its `derivedBy`
  labels declare, as a generated mart's does; its SQL must write that `derivedBy` exactly (#754's review).
