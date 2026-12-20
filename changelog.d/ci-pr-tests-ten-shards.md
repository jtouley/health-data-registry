### Changed

- CI's offline tests now run in 10 shards instead of 2, balanced by each test's recorded time, aiming to bring a
  pull request's run from about 15 minutes to about 5. The 85% coverage floor still applies to every run.
