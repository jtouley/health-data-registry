### Fixed

- `describe_dataset` and `get_provenance` say what the loaded copy holds: its total rows, the rows under each flag
  value with the meaning the contract gives it, and each date or number time dimension's first and last value
  with how many distinct values there are and how many years are missing between them. Such a dimension in
  `dimension_values` is given as first, last and count, never as a list cut at 300; a text one (a season such as
  '2024-25') is still listed value by value. The old "Total rows" line, which names the publisher's summary rows,
  is unchanged. Read from the loaded copy only, never downloaded, and counted once per copy.
- When `query_sql` refuses a column the tables don't have, the refusal now lists the real columns of each source
  the query reads (`available_columns`) and asks again with one of them.
- Provenance columns give the snapshot id and the contract version apart (`audit_snapshot_id`,
  `audit_contract_version`), and no answer calls a snapshot id the data's "version".
