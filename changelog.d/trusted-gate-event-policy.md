### Fixed

- The Trusted gate has failed to start on every pull request since 4 Dec 2026 (#421). From 2 Dec 2026, GitHub
  blocks `pull_request_target` by default in public repositories, and the gate runs on that event so that it uses
  main's copy of its own file. `docs/dev/README.md#the-trusted-gate` and the workflow's header now give the
  maintainer's fix: an active Actions event policy that targets `trusted-gate.yml` only and allows the events in
  its `on:` block. They also say how to check that the gate runs again once the workflow is turned back on, and
  that the policy's scope is right. The workflow itself is unchanged.
