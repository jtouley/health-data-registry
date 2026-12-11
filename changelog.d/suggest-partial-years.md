### Fixed

- `suggest_datasets` names the years a source lacks when it holds only part of the years asked, beside its verdict:
  for "legionellosis in Michigan 2014-2024", NNDSS weekly now says "covers 2022-present only, so not 2014-2021", and
  a source holding one year reads "covers 2023 only" rather than "2023-2023". Before, a source that held any of the
  asked years said nothing of the rest.
