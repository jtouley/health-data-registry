### Added

- A full load from CDC's data portal is now compared with the number of rows CDC counts for that source. If the
  table changed while it was being read, it is read again. If the two still differ, the copy is kept and every
  answer from it says how many rows CDC counted and how many were read.
