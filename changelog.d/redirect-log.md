### Fixed

- The fetch log no longer records a followed redirect as a failed fetch. A source whose type checks and follows
  each redirect itself (a link resolved from publisher metadata, such as the CMS HAI sources, or an `html_table`
  listing) is fetched one request at a time, so each redirect came back as "The link redirected more than 0 times"
  with `status: error`, even when the load succeeded. Once the type asks for the address the redirect pointed to,
  that hop is a row with `status: redirected` and `redirected_to` (the address, with any key removed). A redirect
  the type refuses (out of scope, or one hop too many) stays an `error` row, with `redirected_to` and the reason it
  was not followed (#642).
