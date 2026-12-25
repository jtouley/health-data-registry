### Fixed

- A question that reads a publisher's pages live (such as MDHHS's county STI tables) now reads the publisher's
  robots.txt before deciding how many pages fit in one answer, so a publisher that asks for a longer wait between
  requests gets a plain refusal up front instead of an answer that runs out of time part way.
