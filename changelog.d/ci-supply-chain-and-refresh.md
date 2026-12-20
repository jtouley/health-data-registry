### Security

- The weekly drift check and sitemap snapshots run in Playwright's own container image, pinned by digest and
  matching the Playwright version `uv.lock` pins, instead of downloading Chromium unverified at run time (#348).
- The routing check and the sealed TEST eval install one pinned `age` release, checked against its sha256
  (`scripts/install_age.sh`), instead of whatever the Ubuntu archive has; the routing ranker's output folder is a
  16 MiB tmpfs, so code under test can't fill the runner's disk (#484).

### Fixed

- The weekly refresh keeps a blocked load's lake, so its raw bytes reach the private raw archive for inspection;
  a blocked source is still never published (#152).
- The CROI crawl ends before it crawls when run from any branch but main, so a branch run can't cut CROI's 120 s
  crawl delay short for the next main run (#941).
