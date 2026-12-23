### Fixed

- Issues that the project's own workflows open (refresh, drift, sitemap, discovery, fuzzing, routing, branch
  hygiene, mutation survivors, live checks and CI time) now carry a type, an area and a priority label, or
  `needs-triage`, so they reach the triage queue (#343).
- A failed release opens, or comments on, one "Release failed" issue, and a failed Space deploy one "Space deploy
  failed" issue, instead of showing only on the Actions tab (#530).
- A failed CI run on a push to main, or the nightly run, opens or comments on one "main is red" issue naming the run
  and its failed jobs. It is not a check: nothing waits for it (#998).
