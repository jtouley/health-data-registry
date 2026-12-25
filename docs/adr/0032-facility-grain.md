# 0032. A source may declare that one row is a facility

Status: proposed. The maintainer decides by merging it (hard rule 4).

## Context

CMS's hospital infection file (77hc-ibv8) has one row per hospital and measure. Each row carries the hospital's
street address and telephone number, so the row guard (`adapters/row_guard.py`) reads it as naming a person and
flags the load. The maintainer's condition in
[#556](https://github.com/jtouley/health-data-registry/issues/556) (11 Dec 2026): a narrow, reviewed facility-grain
declaration, once it is shown that the flagged values are the facility's public contact details and that the file has
no person-level field. The evidence is posted there.

## Decision

A catalog entry may declare `facility_grain: {id_column: <the publisher's facility ID column>}`. For that source:

- Columns whose whole name is an address, telephone, city or ZIP are the facility's own. "Patient ZIP", "Home
  Address" or "Residence City" are not.
- The ID column must be present and filled on every row.
- Each facility has one value in each contact column on a page.
- Every other column that names or describes a person (a name, age, sex, race, ethnicity, a date of birth, onset or
  diagnosis, a patient or case ID) flags the load by itself. Without the declaration it takes two person-level
  fields, so this is stricter for those columns.

The rules that need two or more person-level fields, including "most counts are 1", don't run for a declared source:
it can have none beyond its contact columns, and CMS prints many counts of 1.

A source without the declaration is checked exactly as before.

## Consequences

A declaration is a maintainer's reviewed fact about a file. A wrong one would let a file of addresses through where
each made-up "facility" had one address, so it is reviewed like any change to the guard. CMS publishes small counts
(one infection at a named hospital) and suppresses none; answers show them as published.
