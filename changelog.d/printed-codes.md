### Fixed

- Where a publisher printed a code instead of a number (for example "NR"), `get_series` now shows the code as
  printed, with its meaning where the source's contract lists one per code, instead of saying the publisher's cell was
  empty. Where the registry's copy doesn't keep which code was printed, the answer says so.
- A rate that CDC AtlasPlus withheld or doesn't have now gives CDC's own reason, as its case counts already did,
  instead of reading as an empty cell.
