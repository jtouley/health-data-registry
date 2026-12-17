### Added

- `suggest_datasets` includes a feasibility line that takes your question part by part: the condition, each place,
  the years, a finer level such as county, a subgroup such as race, and a measure such as deaths. Each part is:
  - answerable;
  - listed (the condition is listed, and another part says what is missing);
  - a partial period (only some of the years are held);
  - no match (no source that lists the condition covers it);
  - not indexed (no source here lists the condition);
  - not served here;
  - unknown, with how to find out;
  - or per row, for whether a year is provisional, which `get_series` gives on each row until the publishers'
    provisional years are declared.

  None of these is a count of zero cases (#904).
