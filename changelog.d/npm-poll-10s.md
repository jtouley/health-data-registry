### Changed

- The npm release job checks PyPI for the new version every 10 seconds instead of every 30, so it publishes up to 20
  seconds sooner after PyPI has the release. It still gives up after 40 minutes.
