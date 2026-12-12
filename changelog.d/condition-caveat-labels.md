### Changed

- Full lists of a source's caveats now name the condition each condition caveat is about, as "For '<condition>': "
  (#764). This covers `list_caveats`, `describe_dataset`, `query_sql`'s notes, the hub dataset card and the
  Projects kit's card. A caveat filed under two conditions names both and is said once. An answer about one
  condition still carries that condition's caveats as written, without the label.
