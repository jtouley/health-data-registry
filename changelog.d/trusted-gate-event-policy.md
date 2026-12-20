### Fixed

- The Trusted gate has failed to start on every pull request since 2 Dec 2026 (#421). GitHub now blocks
  `pull_request_target` by default in public repositories, and the gate runs on that event so that it uses
  main's copy of its own file. `docs/dev/README.md#the-trusted-gate` and the workflow's header now give the
  maintainer's fix: an Actions event policy that allows `pull_request_target` for `trusted-gate.yml` only, and
  how to check the gate runs again once the workflow is turned back on. The workflow itself is unchanged.
