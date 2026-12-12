### Added

- `https_file` reads a csv or xlsx file whose rows are grouped under headings, such as CDC's HIV tables by sex,
  age and transmission category (`section_rows`, up to three levels, each a catalogued pattern). A heading row is
  not loaded as a record; each row below it keeps the heading's text, as printed, as metadata. A heading no level
  describes refuses the file. A column printed with no label, such as a table's row labels, is kept under a name
  the catalog gives it (`label_column`).
- The `wide_to_long` staging step reads columns named year first (`2021 | No.`, `2021 | Rate`, a year printed
  above each pair of columns) with `key_first`.
