### Changed

- Each fact about a dataset is written in one file. `make contracts` now writes the hub product's output ports from
  the catalog and contracts, the topic products' input ports and versions, and each data product view's columns from
  its mart, and the private-store fill lists its sources from the catalog.

### Fixed

- The hub's data product file called Detroit's five dashboards and MDHHS's measles dashboard "private tier". They are
  read live and never stored, so they now read "Listed, not hosted" with the catalog's tier, `live`, as the other
  sources read live do. MDHHS's STI tables were still described as never stored; they are kept in a private store.
