### Fixed

- `compare_rates` compares infection types, hospital units, facility types, procedures, teaching status and
  hospital size in CDC's NHSN antimicrobial resistance table (it said there were no published figures). Where CDC
  gives a split only inside another one (units within CLABSI or CAUTI), each is compared on its own (#1272).

### Added

- `get_series` and `get_trend` take `group_by` and `group`, so "is it rising in CAUTI?" is one question.
