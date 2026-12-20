### Changed

- A pull request's CI no longer starts ten Python 3.13 test jobs that test nothing (#997). Python 3.13's shards now
  run in a job of their own, only on a run that tests on 3.13: a push to main, the merge queue, the nightly run
  and a run by hand. The runners they took on every pull request go to the 3.12 shards.
