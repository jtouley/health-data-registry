### Fixed

- Keys made from a printed label no longer keep the zero-width spaces CDC prints after some hyphens, so
  `Non-U.S. Residents` and `COVID-19` typed normally match the printed labels. In the annual NNDSS tables' data mart,
  `condition_key` now holds the label without them and a new `condition` column holds it as printed (#470).
