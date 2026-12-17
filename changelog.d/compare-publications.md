### Added

- `compare_publications` (and the `compare-publications` command): did a year's figure change when the next year's
  table printed it again? For NNDSS, one row per reporting area at one MMWR week, pairing year Y's own
  year-to-date with the Y+1 table's prior-year year-to-date. Each row has both figures, their flags, what each
  side holds, the difference for two numbers, each side's case status and the publisher's row keys. A
  `pairing_summary` counts the areas by pairing status, place kind and transition, and gives the national row
  apart. A week the later year doesn't have (a 53-week year) is said, never bridged. Neither figure is called
  final, and no reason for a change is given (#903).
