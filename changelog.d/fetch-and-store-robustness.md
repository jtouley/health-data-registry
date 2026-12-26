### Fixed

- A page read with the browser whose source has one host resolves no other name or address, so a redirect
  elsewhere is never requested (without an egress proxy).
- A report whose last page holds only the grand total is read.
- A workbook cell reference of row 0 is refused rather than dropped.
- Two downloads of one private store at once no longer share a folder, and the hub cache tolerates a file
  another process removed or a write that was interrupted.
