### Fixed

- Statistical helpers (`stats.py`) now refuse `NaN`/`Inf` inputs and guard against exponential overflow and
  weight/draw underflow with `StatsError` instead of raising unhandled `OverflowError`, `ValueError`, or
  `ZeroDivisionError`.
