### Fixed

- AHEAD's 2026 figures were read as a full year. Its notes mark 2025 and 2026 preliminary and 2026 a part year
  (diagnoses through June, linkage through March), but the year cell carries no mark, so a trend over 2017-2026
  treated half of 2026 as a whole year and looked like a decline. The contract now quotes those notes as
  `idDimensions.periodStatuses`, tied to the workbook's sha256, so a later file cannot inherit a stale label.
  Every year is kept; 2026 is qualified as a part year, and a count trend shows its count so far beside the fit
  rather than fitting it (#594).
