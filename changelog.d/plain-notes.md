### Changed

- Answers now label the next step one way, "What to do next:", in notes as well as in declines, so one reply no
  longer says both "Next step:" and "What to do next:" (#954). A restricted source the hosted server doesn't read
  yet now gives the publisher's own page as that next step.
- The parts printed beside a table in plain text now come under plain headings instead of field names: "How to
  present these figures", "Outside this registry (ask another connector)", "IHME GBD connector call to run next",
  "Literature connectors to search", "Counts over the reporting areas" and "Review worksheet" (#954). When no
  source could be read, the reply no longer prints the decline's code. `fmt="json"` keeps every key and code
  as before.
