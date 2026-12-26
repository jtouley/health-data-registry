### Changed

- The private-store fill reads one publisher site with one job at a time, in small batches, and doesn't download a
  file it already holds.
- After a refusal from a site, the private-store jobs don't ask it again until the wait is over; the last good copies
  stay.
