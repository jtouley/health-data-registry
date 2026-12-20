### Removed

- The Trusted gate's `merge_group` trigger (the gate audit's G7): main has no merge queue, and a queue would run the
  queued commit's copy of the workflow. The gate now runs on `pull_request_target` only.

### Added

- The Trusted gate flags a new or changed collection hook in a `conftest.py` (`pytest_ignore_collect`,
  `pytest_collection_modifyitems` and the others that decide which tests run), as it does a test deselection; an
  entry allows one version of the hook (#1045).
