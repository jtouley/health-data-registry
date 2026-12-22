### Security

- Trusted gate (`ratchet.py`): tighten four checks — flag removed or narrowed `pull_request` trigger filters
  (`paths`, `paths-ignore`, `branches`, `branches-ignore`, `types`) on required-check workflows (allowlistable from
  `main`), fingerprint pre-commit top-level (`exclude`, `files`, `default_stages`) and per-hook execution/scope keys
  (including `language`, `always_run`, `pass_filenames`, `repo`, `rev`), detect top-level assignment, `+=`, import,
  and star-import bindings for collection hooks and `pytest_plugins` in `conftest.py`, and include `_pytest.outcomes`
  `skip`/`xfail`/`importorskip` in `ImportFrom` alias resolution.
