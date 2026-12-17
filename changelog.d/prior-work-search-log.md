### Added

- The "Refine my hypothesis" helper now keeps a search log while checking that a question is new (#907), as a
  table in the same artifact as the hypothesis card. It has one row per search, including searches that failed or
  whose tool isn't connected. Each row gives the tool, date, exact search words and filters, which conferences and
  years were searched, how many results came back, and which records were read and kept. Each record is listed
  once by its DOI or PMID, or else by its conference, year and abstract number. A conference abstract and a later
  paper are linked for the clinician to check, never merged. The log holds no patient information or passwords,
  and nothing is logged on the server.
