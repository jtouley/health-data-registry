### Fixed

- A figure is read as a number only when the publisher wrote a plain number. Text such as "nan", "inf" or "1_000"
  in a number column, and a count with a fraction too small to show at six decimal places, are now left empty
  and reported with the answer, instead of being read as a number.
