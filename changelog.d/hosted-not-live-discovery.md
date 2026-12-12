### Fixed

- On the hosted server, search_datasets, suggest_datasets and list_sources now name a catalogued source that
  matches the question but isn't live there yet (for example CDC ArboNET for West Nile virus), marked "not yet
  live", with its publisher and the publisher's own page for the data, and no figures. Before, a physician could be
  told the registry had no data at all. The refusal for a source that isn't live names the same page as its next step.
- When no source matches, the answer now tells the assistant to say so, to name the publisher that collects the
  data if it knows it (as general knowledge, not from this registry), and not to present figures from news reports
  or memory as surveillance data.
