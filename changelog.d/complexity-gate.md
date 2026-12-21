### Added

- A cognitive complexity gate (complexipy) in the commit hooks and CI's Checks job: a function a change adds or makes
  worse may not score over 15, compared with the merge base of the base branch. Functions the change leaves alone
  pass, so the code over the limit today passes until it is touched. Only config is committed, no baseline file.
