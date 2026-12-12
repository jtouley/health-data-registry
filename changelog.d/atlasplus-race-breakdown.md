### Added

- `cdc_atlasplus_hiv_historic`: get_series reads CDC's national HIV figures by race/ethnicity from CDC's own rows,
  under CDC's own labels, with CDC's note that each race group is non-Hispanic beside every row. Each CDC label is
  read as the non-Hispanic group it is: "non-Hispanic White", "non-Hispanic Black" or CDC's own
  "Black/African American" read CDC's rows, while "White", "Asian", "AI/AN" or "Black" of any origin read none and
  the answer lists CDC's groups. "Hispanic" reads CDC's Hispanic/Latino (any race).
- Semantic models: a breakdown may declare `label_groups`, the group each publisher label is (from the publisher's
  codebook), so a label that would read as a wider group is matched only by its own group's words.
  `_question_words.yaml` 0.6.0 adds White, Asian and Multiracial of any origin and non-Hispanic Multiracial.
