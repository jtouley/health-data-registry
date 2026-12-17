### Changed

- When a tool can't answer, its plain-text reply now reads as sentences only: what happened, "What to do next:" and
  any close spellings, nearest places or other sources under their own plain headings. It no longer prints a
  status code or field names (`refused: …`, `next_step: …`, `did_you_mean: …`), and next steps no longer name
  fields. JSON replies keep `refused` and `next_step` for programs (#949).
