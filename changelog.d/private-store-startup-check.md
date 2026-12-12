### Added

- The hosted server now checks, once at start-up, whether its read token can see each private store's hub dataset
  it serves (#812). One line in the start-up log names each source and its state: visible, not visible (not created
  yet, or not visible to this token), not private, disabled, token refused, hub not reached, or not configured (only
  one of `HDR_PRIVATE_HF_OWNER` and `HDR_PRIVATE_HF_TOKEN` set). A store that isn't visible is still read live, as
  before its first fill, and the server still starts: the check only reports, so the maintainer can fix the setup
  instead of finding it from one warning per question. The line goes through the content-free counters' logger and
  names sources and states only, never a token or a question.
