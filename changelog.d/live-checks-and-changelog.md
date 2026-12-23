### Fixed

- The nightly live checks wait before their one retry of a failed check, so a publisher's rate limit can reset
  first. The wait is read from `control_plane/live_checks.yaml` (`retry_wait_s`); without it the job runs
  no check and says which setting is missing.
- The nightly live checks' public tracking issue no longer quotes failure messages for sources whose licence
  forbids publishing their data, such as WHO's: it captures child pytest output so restricted values never reach the public job log, and names the check with a note that its details are not quoted.
- `make changelog` now points the `[Unreleased]` link at the changes since the version it just released.
