### Added

- `mdhhs_sti_county`: MDHHS's chlamydia, gonorrhea, primary and secondary syphilis and all-syphilis cases and rates
  per 100,000, by sex, for Michigan and each of its 83 counties, 2001-2024 (#549). michigan.gov's terms forbid
  copying, so it is read live for each question, 10 s a page, never stored, with the terms on every answer. A
  question reads only its places' pages, with Michigan's beside a county's: "Wayne County, Michigan" is four pages,
  about 40 s (#593). A question needing more pages than one answer allows (more than five counties) is refused in
  plain words before any request, with a next step. MDHHS's own marks stay as printed: a dash is its zero, an asterisk a figure it withholds, and neither becomes a number. Michigan's
  rows are MDHHS's own, never summed from counties. Questions about other states or the whole country don't read
  it.
- html_table reads text printed once on a page (`page_fields`, e.g. the heading that names the place), and
  wide_to_long names a bare year column's values (`value_names`) and cuts a rate from its printed margin
  (`split`); both are declared in the catalog and change nothing for sources that don't set them.

### Changed

- `mdhhs_measles_county` names michigan.gov's terms as its licence (it said no terms were stated); it stays read
  live and never stored. Contract 0.3.0.
