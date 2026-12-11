### Fixed

- A tool call with an argument name the tool doesn't take is declined in plain words, naming it and the nearest
  name the tool takes ("get_rate has no argument 'location'… The nearest name get_rate takes: 'locations'").
  Before, the server dropped the unknown argument silently and answered for every place. A missing argument, a
  value that can't be read (with what the argument takes, such as "a whole number, such as 2023") and an unknown
  tool name are declined the same way instead of with a raw validation error. The caller's values are never
  repeated back.
