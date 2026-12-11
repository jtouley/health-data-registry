### Fixed

- A tool call with a misnamed argument is answered in plain words naming it and the nearest name the tool takes
  ("get_rate has no argument 'location' (did you mean 'locations'?)"), instead of being dropped silently, which
  answered for every place. A missing or unreadable argument is named the same way instead of a raw validation
  error. The caller's values are never repeated back.
