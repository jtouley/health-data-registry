### Fixed

- CDC ArboNET all-cases counts were compared by place or year with no warning. CDC says non-neuroinvasive
  disease is under-reported and those counts should not be used to compare locations or time. The all-cases
  series now declare that advice; `get_rate`, `compare_rates` and `get_trend` still show the figure, say so in
  plain words, and put the neuroinvasive figure beside it (#623).
