### Fixed

- `query_sql` now says "There is no column named ..." and offers close spellings for a column that doesn't exist
  inside a WITH part or an inner query, as it does in the outer query (#1075).
