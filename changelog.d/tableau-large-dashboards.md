### Fixed

- Dashboards that send a large answer (Michigan's respiratory immunization dashboard sends about 30 MB) or answer
  slowly (Detroit's) are now read instead of looking empty, and a map with a mark that has no location is read with
  that mark's place left empty.
