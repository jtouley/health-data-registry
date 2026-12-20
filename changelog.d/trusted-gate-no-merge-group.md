### Removed

- The Trusted gate's `merge_group` trigger (the gate audit's G7): main has no merge queue, and a queue would run the
  queued commit's copy of the workflow. The gate now runs on `pull_request_target` only.
