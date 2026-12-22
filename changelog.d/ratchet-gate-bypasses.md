### Security

- Trusted gate (`ratchet.py`): close four bypasses — inspect `pull_request` workflow triggers on required checks,
  hash pre-commit hook scope/entry configs so hooks cannot be neutralized without removing their `id`, detect
  non-`def` collection-hook bindings and `pytest_plugins` in `conftest.py`, and include `_pytest` in
  `ImportFrom` skip alias resolution.
