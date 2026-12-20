### Changed

- CodeQL is split in two: `codeql.yml` analyses the Python code and `codeql-actions.yml` the workflows. A pull
  request starts each only when it changes what that one reads, so a docs-only pull request starts neither. Pushes to
  main, the merge queue and the weekly runs still analyse both, under the same code-scanning categories.
