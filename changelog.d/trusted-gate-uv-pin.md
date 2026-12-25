### Changed

- The Trusted gate runs the uv version `.uv-version` names and the Python `.python-version` names, both read from
  main, and verifies the uv download against a checksum, so the tools that judge a pull request change only through
  a pull request (#1031).
