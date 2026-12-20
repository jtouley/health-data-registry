### Changed

- A pull request's CI now runs its tests on Python 3.12 only, in 10 shards instead of 2 per Python. A PR's run
  goes from about 15 minutes to about 5. Pushes to main, the merge queue, the nightly run and runs by hand still
  test on 3.12 and 3.13, now in 10 shards each, so a break that shows on 3.13 alone appears on main's push run
  after the merge. The 85% coverage floor still applies on every run, to each Python the run tested.
