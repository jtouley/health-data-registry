### Added

- The vector-borne and zoonotic data product, `contracts/products/vector_borne_zoonotic.odps.yaml` ("West
  Nile, Lyme, ehrlichiosis by place and season?"), with its first output port `lyme_county_cases`: a data
  product view of CDC's Lyme disease county mart for 2022 onward that keeps every row, suppressed and unknown
  counties included with their statuses in words, and names the source on each row. Every column passes
  through unchanged and nothing is summed. The product answers Lyme only for now: ArboNET West Nile cases, the
  NNDSS rows that carry ehrlichiosis and the earlier Lyme eras are already loaded and are later ports, the eras
  never one trend with this one. No tool reads views yet (ADR 0020, proposed).
