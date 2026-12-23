### Added

- A weekly crawl report: the share of scheduled sources pulled on time against a 99% target, the error budget over
  four weeks, and the reason each missed source gave. It is kept on one GitHub issue.
- A crawl that failed is tried again an hour later, then four hours after that, running only the jobs that failed. One
  publisher being down for a morning no longer costs the week's data release.

### Changed

- One publisher being down no longer holds back the week's data release: that source stays at its last good pull,
  dated as it was pulled. Any source can also be pulled on its own, at any time, and published.
- Raw publisher files are archived in the private lake after every refresh. A missing Hugging Face token now fails the
  refresh instead of passing with nothing published.

### Fixed

- The CROI crawl accepts abstract pages whose address carries no year. One such page used to stop its whole year.
