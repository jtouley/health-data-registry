### Fixed

- On the hosted server, `search_datasets`, `suggest_datasets` and `list_sources` now also apply the hub release's
  own go-live check, from the release's manifest alone (#814). A source whose release fails that check is now
  marked "not yet live on this server" with its publisher's page. For example, a release published before the
  source passed, or one that passed for an earlier way of reading it. Before, such a source was shown as fitting
  and then refused when `get_series` read it.
