### Changed

- The private-store jobs read one publisher site with one job at a time, in small batches, and don't download a file
  they already hold.
- After a refusal from a site, none of those jobs asks it again until the wait set in the catalog is over; the last
  good copies stay.
