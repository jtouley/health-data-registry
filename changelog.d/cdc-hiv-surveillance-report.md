### Added

- New source, draft (contract not yet reviewed): `cdc_hiv_surveillance_report`, HIV diagnoses in 2024 and persons
  living with diagnosed HIV at year-end 2024 for each state, DC and U.S. territory, counts and CDC's rates per
  100,000, from Table 16 of CDC's NHSS data release workbook, read as config on the `https_file` type. Diagnoses
  answer an HIV question; prevalence answers only a question about prevalence or people living with HIV. A rate
  question reads CDC's own rate per 100,000, not one computed here. CDC's subtotal and total rows are marked and
  never added. Mart `fct_cdc_hiv_surveillance_report`, generated from its model contract: every printed row kept,
  each with its place level (state or DC, territory or freely associated state, CDC's subtotal or all-areas total)
  and CDC's caution on any count under 12 beside the figure.
- `https_file` reads a header printed over several rows (`header_rows_above`, a merged cell's text in every
  column it spans), can number each row as metadata (`row_field`), and can carry a value printed above the header,
  such as a title's year (`printed_fields`, a catalogued one-group pattern; no match refuses the file).
