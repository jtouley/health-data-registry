### Changed

- A metadata-only contract change no longer needs an owner compatibility decision (the maintainer's decision of
  20 Dec 2026, ADR 0026). A hub release or lake snapshot built with the earlier text is read when every path that
  changed since is metadata. The server works this out when it loads, from the earlier text kept byte for byte in
  `contracts/_history`, and refuses anything else, including a change it can't classify. Rules, terms and schema
  changes still need a rebuilt release. `make contract-versions` asks for the earlier text instead of printing a
  `decide compatibility` command.
