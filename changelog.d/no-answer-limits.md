### Removed

- The hosted server no longer limits how often questions come or how much an answer holds (the maintainer's
  decision of 12 Dec 2026). Gone: the rate limits per conversation, without a conversation id and overall, the
  session ids and buckets they used, the cap on calls waiting for the engine, the 140,000-character result
  backstop, the refusal of one row too long for a page (it now comes whole on a page of its own), the 64 MiB cap
  on a query's reply, the 2,000-character cap on a `suggest_datasets` question, the first-300 cut of a
  dimension's values in `describe_dataset`, and the 5,000-row default in the SQL guard. The `HDR_RATE_*` and
  `HDR_QUERY_RESULT_MB` settings are no longer read. Data-quality checks, the read-only SQL guard, HTTPS-only
  catalogued hosts, licence rules and the per-call deadline stay.
