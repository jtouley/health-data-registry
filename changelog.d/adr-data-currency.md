### Added

- ADR 0022 (proposed): how current each number is. Contracts declare the publisher's update cadence, usual delay,
  first period, which periods are final or provisional, and its own cutoff dates, each from the publisher's words;
  each load records the latest period it holds; and every answer will say the latest period it holds, how often the
  publisher updates it and when we last fetched it, with a plain caveat and a next step when newer data is overdue.
