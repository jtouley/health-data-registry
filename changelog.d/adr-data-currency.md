### Added

- ADR 0022 (proposed): how current each number is. Contracts declare the publisher's update cadence, usual delay,
  first period, which periods are final or provisional, and its own cutoff dates, each from the publisher's words;
  each load records the latest period it holds. Answers don't volunteer it: describe_dataset and get_provenance show
  it, and Claude answers from them when someone asks how recent or complete the data is. Answers keep the
  publisher's own provisional marks on rows.
