### Added

- ADR 0022 (proposed): how current each number is. Contracts declare the publisher's update cadence, usual lag,
  first period, which periods are final or provisional, and its own cutoff dates, each from the publisher's words;
  each load records the latest period it holds; and every answer is to say "data through, updated, checked" in plain
  words, with a caveat when the data is overdue.
