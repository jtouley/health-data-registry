### Added

- ADR 0022 (accepted 12 Dec 2026): how current each number is. Contracts declare the publisher's update cadence,
  usual delay, first period, which periods are final or provisional, and its own cutoff dates, each from the
  publisher's words; each load records the latest period it holds. Answers don't volunteer any of this:
  `describe_dataset` and `get_provenance` show it, and Claude answers from them when someone asks how current or
  complete the data is. Answers keep the publisher's own provisional marks on rows.
