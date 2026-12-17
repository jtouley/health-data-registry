### Changed

- Each private store's catalog entry now says what the store holds (#768): `private_store: records` for the
  publisher's records as sent, which the source's models read on each question (MDHHS STI county tables), or
  `private_store: rows` for rows by contract column that the tools read themselves (the four conference abstract
  indexes). Before, the kind followed from whether the entry also declared `models` or `dbt_models`, so removing one
  of those could quietly switch how a store was read. Now `validate` refuses an entry whose kind doesn't fit its
  models, and a store of rows that says nowhere where its models are. Each new partition's manifest records its
  kind. An answer leaves out a partition that holds the other kind and says so in a note, and a private-tier dbt
  build and its pin leave it out too, with a warning. Partitions stored earlier are read as before: their kind
  follows from whether their manifest names the pages they were read from.
