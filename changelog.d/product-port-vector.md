### Added

- The vector-borne and zoonotic product's first port: `lyme_county_cases` ("West Nile, Lyme, ehrlichiosis by place
  and season?"). A dbt view over CDC's Lyme disease county fact for 2022 onward that keeps every row, suppressed and
  unknown counties included with their statuses in words, and names the source on each row. Nothing is summed; the
  earlier case-definition eras and NNDSS arboviral rows are later ports, never one trend with this one. No tool reads
  it yet.
