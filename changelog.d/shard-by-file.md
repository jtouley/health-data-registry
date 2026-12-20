### Changed

- CI's test shards now split the suite by whole test files instead of single tests. Each shard collects only
  its own files, so a runner no longer spends its first minute collecting the tests the other nine run, and a test
  module's setup runs on one shard instead of all ten. Locally a shard with coverage went from about 129 s to about
  72 s. The weights in `tests/shard_weights.json` are now per file, and the coverage floor is unchanged.
