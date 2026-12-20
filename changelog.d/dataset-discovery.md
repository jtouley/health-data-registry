### Added

- Dataset discovery (ADR 0025, proposed): `health-data-registry discover` and a weekly workflow list the public
  datasets of the portals in `control_plane/discovery.yaml` (data.cdc.gov first), mark the ones the catalog already
  holds, and ask an automated screen about each new or changed one. The run goes to the private ops dataset
  `health-data-registry-ops-source-index` under `discovery/`. The screen's answers are a suggestion for a reviewer,
  never a fact; how current a dataset is comes from the publisher's own date; a dataset that may hold one row per
  person is marked and listed by name and columns only. Nothing is loaded. The tool that shows the list comes next.
