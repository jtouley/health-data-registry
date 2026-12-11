### Fixed

- `suggest_datasets` names the years a source lacks when it holds only part of the years asked, beside its verdict:
  for "legionellosis in Michigan 2014-2024", NNDSS weekly now says "holds 2022 onward only, so nothing for 2014 to 2021".
  Among sources otherwise equal, the one that holds more of the asked years comes first. Before, a source that held
  any of the asked years said nothing of the rest.
- A source that covers a single year shows it as "2023" rather than "2023-2023" in `list_sources`,
  `search_datasets`, `describe_dataset`, `suggest_datasets` and the `query_sql` notes.
