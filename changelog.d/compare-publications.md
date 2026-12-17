### Added

- `compare_publications` (and the `compare-publications` command): did a year's figure change when the next year's
  table printed it again? For CDC's NNDSS weekly tables, one row per reporting area at one MMWR week, pairing year
  Y's own year-to-date with the Y+1 table's prior-year year-to-date. Each row has both figures, their flags, what
  each side holds, the difference for two numbers, each side's case status and the publisher's row keys. A
  `pairing_summary` counts the areas by pairing status, place kind and transition, and shows the national row
  separately. A week the later year doesn't have (week 53) is reported as unpaired, never matched to another week.
  Neither figure is called final, and no reason for a change is given (#903).
