### Fixed

- The fetch log no longer records a followed redirect as a failed fetch. A source whose type checks and follows
  each redirect itself (a link resolved from publisher metadata, such as the CMS HAI sources, or an `html_table`
  listing) is fetched one request at a time, so each redirect came back as "The link redirected more than 0 times"
  with `status: error`, even when the load succeeded. That hop is now a row with `status: redirected` and
  `redirected_to` (the address it pointed to, with any key removed), and it is still handed to the type to check
  before it is followed (#642).
