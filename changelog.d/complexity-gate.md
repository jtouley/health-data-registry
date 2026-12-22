### Added

- A cognitive complexity gate (complexipy) in the commit hooks and CI's Checks job: a function a change adds may not
  score over 15, and an edited function over 15 may not score higher than at the merge base of the base branch.
  Functions the change leaves alone pass, so code already over the limit passes until it is touched. A moved file
  or a renamed function counts as new.
