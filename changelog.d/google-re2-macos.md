### Fixed

- Installing on macOS 13 or 14 no longer tries to build the `google-re2` dependency from source: its newest release
  supports macOS 15 and later only, so the registry keeps to the one before.
