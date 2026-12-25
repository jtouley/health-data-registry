# C. auris: CDC's tracking page beside NNDSS

Research note for reviewers of the [NNDSS weekly contract](../../../contracts/cdc_nndss_weekly.odcs.yaml). One of its
open questions is whether the next year's table restates a year's C. auris count, and it cites this folder. The
contract holds the facts that change a number. This note keeps only the comparison it points to.

## What the tracking page counts

The [Tracking *C. auris*](https://www.cdc.gov/candida-auris/tracking-c-auris/index.html) page is not in the catalog
(read 24 Nov 2026; not re-read since, because www.cdc.gov refused the request on 25 Dec 2026).

| | Tracking page | NNDSS weekly, clinical |
|---|---|---|
| Counts | Clinical cases; screening cases are left out of the state map | Cases sent by a jurisdiction |
| Dated by | Specimen collection date | The jurisdiction's MMWR week |
| Placed by | Where the specimen was collected | Reporting jurisdiction (the contract's `geographyBasis`) |
| Status | No provisional or final mark | Provisional |

The two count clinical cases by different rules, so a match or a gap between them shows neither is wrong. The page
does not name the surveillance system behind it.

## Michigan, one example

| Year | Tracking page | NNDSS clinical, the year's own table (`m3`) | NNDSS clinical, next year's table (`m4`) |
|---|---|---|---|
| 2024 | 184 | 174 (week 52) | 184 (week 52) |
| 2025 | 248 | 178 (week 53) | not yet published |

For screening, NNDSS gives 643 for 2024 in that year's table and 689 in the next year's.

The NNDSS figures were read from [data.cdc.gov](https://data.cdc.gov/resource/x9gk-5huc.json) on 25 Dec 2026. The
tracking page figures are from 24 Nov 2026. One state-year that matches does not show that `m4` and the tracking page
count the same thing.
