### Added

- The hosted server now checks, once at start-up, whether its read token can see each private store's hub dataset
  it serves (#812). One line in the start-up log names each source and its state: `visible`, `not_visible` (not
  created yet, or not visible to this token), `not_private`, `disabled`, `token_refused`, `not_reached` or
  `not_configured` (the owner or the token not set, or the owner not a valid name). A store that is `token_refused`
  or `not_private` refuses every question; any other store that isn't visible is read live from the publisher for
  a question that names places, and refuses the rest. The server serves either way: the check only reports, and
  each hub call is cut off at the tool-call deadline. `docs/dev/hosting.md` gives the fix for each state. The line
  names sources and states only, never a token or a question.
