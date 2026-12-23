### Fixed

- A PDF or other file that the browser starts as a download is kept as the fetch result, so a source marked
  `browser: true` can read it.
- A large page, such as a health department's sitemap, is no longer saved empty because the browser closed too soon.
