### Changed

- `query_sql` qualifies every way of combining rows, not only sums (#214, #298). A count, `count_if`, a largest or
  smallest value, an average, a product or a rank across places that takes in the publisher's total rows (such as
  the national row beside the states) now says so in the method notes, with the same figure without the total rows
  in a column beside it. An average, largest or smallest value of a count with no number says it reads the reported
  values only, with how many had no number beside it, and an average or product of weekly counts across weeks says
  that weekly counts undercount the year. `count_if` and a sum of ones now give one answer on one table.
- A `query_sql` answer that may read *C. auris* screening rows (any label the source's contract declares is not
  incidence) now carries that declaration's reason in its caveats, with the clinical cases' label to ask for
  beside it, so a rate worked out in SQL from screening detections says what it is (#217).
