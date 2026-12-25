# NNDSS weekly: findings (CDC x9gk-5huc, downloaded 2026-12-25 UTC)

Data: 2,100,840 rows, MMWR 2022 week 1 to 2026 week 50 (2022-2024: 52 weeks, 2025: 53, 2026: 50), 139 labels,
max `:updated_at` 2026-12-23. 22 CSV pages of `resource/x9gk-5huc.csv` ($limit=100000, $order=:id) in data/, loaded
into n.duckdb as table t (all text; year, week, m1-m4 cast to integers). Repo at 2715d70; nothing edited.

Load statement:
```sql
CREATE TABLE t AS SELECT * REPLACE (year::INT AS year, week::INT AS week, m1::BIGINT AS m1, m2::BIGINT AS m2, m3::BIGINT AS m3, m4::BIGINT AS m4) FROM read_csv('data/page*.csv', all_varchar=true, header=true);
```

## Incidental findings (not asked, affect the issues)

1. MMWR 2023 week 12 is printed in ALPHABETICAL sort_order for all 113 labels, so printedUnder reads the wrong
   headings. Recomputing the place_level CASE on raw rows: 1,130 jurisdiction rows have no heading (not keyed),
   678 fall under a summary row (not keyed), 452 rows of UT/VT/VA/WA read as 'territory', 226 rows of Guam and
   Puerto Rico read as 'state'. Other states sit under the wrong division (still 'state'). Not run through dbt.
   No existing rule catches it (values are still 11 digits).
2. sort_order_eleven_digits (warn) fails on live data: 420 rows, 2026 weeks 5-7, 2 labels, values like
   '20260500910.01' (14 characters).

## Method files
q.py (runs SQL), q321.sql, q321b.sql, q591.sql, q591b.sql, q435.py, qcore.sql, scripts/rename.py, scripts/deaths.py,
scripts/emptyflag_plugin.py.

## #137 flags

```sql
-- #137 rows per flag code by year
SELECT year, col, coalesce(flag,'(none)') flag, count(*) n, count(val) with_number FROM (SELECT year,'m1' col,m1_flag flag,m1 val FROM t UNION ALL SELECT year,'m2',m2_flag,m2 FROM t UNION ALL SELECT year,'m3',m3_flag,m3 FROM t UNION ALL SELECT year,'m4',m4_flag,m4 FROM t) GROUP BY ALL ORDER BY col,year,flag;
-- #137 any MMWR week with no flag at all
WITH w AS (SELECT year,week,count(m1_flag) f1,count(m2_flag) f2,count(m3_flag) f3,count(m4_flag) f4 FROM t GROUP BY ALL) SELECT count(*) n_weeks, count(*) FILTER (f1=0) m1_none, count(*) FILTER (f2=0) m2_none, count(*) FILTER (f3=0) m3_none, count(*) FILTER (f4=0) m4_none, min(f1),min(f2),min(f3),min(f4) FROM w;
-- #137 any year
SELECT year, count(m1_flag), count(m2_flag), count(m3_flag), count(m4_flag) FROM t GROUP BY 1 ORDER BY 1;
-- #216 empty with no flag
SELECT year, count(*) FILTER (m1 IS NULL AND (m1_flag IS NULL OR trim(m1_flag)='')) m1, count(*) FILTER (m2 IS NULL AND (m2_flag IS NULL OR trim(m2_flag)='')) m2, count(*) FILTER (m3 IS NULL AND (m3_flag IS NULL OR trim(m3_flag)='')) m3, count(*) FILTER (m4 IS NULL AND (m4_flag IS NULL OR trim(m4_flag)='')) m4 FROM t GROUP BY 1 ORDER BY 1;
```

Output:

```text
-- year | col | flag | n | with_number
2022 | m1 | - | 387094 | 34176
2022 | m1 | N | 12578 | 0
2022 | m1 | U | 728 | 0
2023 | m1 | (none) | 755 | 755
2023 | m1 | - | 396512 | 39807
2023 | m1 | N | 15152 | 0
2023 | m1 | U | 651 | 0
2024 | m1 | - | 406938 | 48938
2024 | m1 | N | 16465 | 0
2024 | m1 | U | 2477 | 0
2025 | m1 | (none) | 49419 | 49419
2025 | m1 | - | 374666 | 0
2025 | m1 | N | 16672 | 0
2025 | m1 | U | 733 | 0
2026 | m1 | (none) | 46489 | 46489
2026 | m1 | - | 353116 | 0
2026 | m1 | N | 16177 | 0
2026 | m1 | U | 4218 | 0
2022 | m2 | - | 347684 | 347684
2022 | m2 | NC | 52716 | 0
2023 | m2 | (none) | 7176 | 7176
2023 | m2 | - | 367695 | 367695
2023 | m2 | NC | 38199 | 0
2024 | m2 | - | 383007 | 383007
2024 | m2 | NC | 42873 | 0
2025 | m2 | (none) | 376334 | 376334
2025 | m2 | NC | 65156 | 0
2026 | m2 | (none) | 398108 | 398108
2026 | m2 | NC | 21892 | 0
2022 | m3 | - | 387094 | 123556
2022 | m3 | N | 12578 | 0
2022 | m3 | U | 728 | 0
2023 | m3 | (none) | 2192 | 2192
2023 | m3 | - | 395075 | 138591
2023 | m3 | N | 15152 | 0
2023 | m3 | U | 651 | 0
2024 | m3 | - | 406938 | 156721
2024 | m3 | N | 16465 | 0
2024 | m3 | U | 2477 | 0
2025 | m3 | (none) | 159422 | 159422
2025 | m3 | - | 264663 | 0
2025 | m3 | N | 16672 | 0
2025 | m3 | U | 733 | 0
2026 | m3 | (none) | 143535 | 143535
2026 | m3 | - | 256070 | 0
2026 | m3 | N | 16177 | 0
2026 | m3 | U | 4218 | 0
2022 | m4 | - | 384084 | 136339
2022 | m4 | N | 12578 | 0
2022 | m4 | NN | 3010 | 0
2022 | m4 | U | 728 | 0
2023 | m4 | (none) | 2258 | 2258
2023 | m4 | - | 381877 | 142098
2023 | m4 | N | 13741 | 0
2023 | m4 | NN | 14553 | 0
2023 | m4 | U | 641 | 0
2024 | m4 | - | 386588 | 154782
2024 | m4 | N | 13511 | 0
2024 | m4 | NN | 10920 | 0
2024 | m4 | NP | 14560 | 0
2024 | m4 | U | 301 | 0
2025 | m4 | (none) | 179871 | 179871
2025 | m4 | - | 240509 | 0
2025 | m4 | N | 16667 | 0
2025 | m4 | NN | 3710 | 0
2025 | m4 | U | 733 | 0
2026 | m4 | (none) | 167260 | 167260
2026 | m4 | - | 230848 | 0
2026 | m4 | N | 16141 | 0
2026 | m4 | NN | 3500 | 0
2026 | m4 | U | 2251 | 0

-- n_weeks | m1_none | m2_none | m3_none | m4_none | min(f1) | min(f2) | min(f3) | min(f4)
259 | 0 | 0 | 0 | 0 | 7155 | 400 | 4579 | 4290

-- year | count(m1_flag) | count(m2_flag) | count(m3_flag) | count(m4_flag)
2022 | 400400 | 400400 | 400400 | 400400
2023 | 412315 | 405894 | 410878 | 410812
2024 | 425880 | 425880 | 425880 | 425880
2025 | 392071 | 65156 | 282068 | 261619
2026 | 373511 | 21892 | 276465 | 252740

-- year | m1 | m2 | m3 | m4
2022 | 0 | 0 | 0 | 0
2023 | 0 | 0 | 0 | 0
2024 | 0 | 0 | 0 | 0
2025 | 0 | 0 | 0 | 0
2026 | 0 | 0 | 0 | 0
```


Answer: no flag column is ever without a flag in any of the 259 MMWR weeks or any year. Minimum non-null flags per
week: m1 7,155, m2 400, m3 4,579, m4 4,290. Only m1_flag carries a code rule (m1_flag_codes, error). An all-empty
column would be "not evaluated", which still blocks (quality.py _leaves_nothing_judged), so the question is live
for narrow loads only.

Codebook (https://data.cdc.gov/api/views/x9gk-5huc.json), dataset description, verbatim. It defines each code and
says NOTHING about when a flag is present (column descriptions for the flags are empty):
> U: Unavailable — The reporting jurisdiction was unable to send the data to CDC or CDC was unable to process the data.
> -: No reported cases — The reporting jurisdiction did not submit any cases to CDC.
> N: Not reportable — The disease or condition was not reportable by law, statute, or regulation in the reporting jurisdiction.
> NN: Not nationally notifiable — This condition was not designated as being nationally notifiable.
> NP: Nationally notifiable but not published.
> NC: Not calculated — There is insufficient data available to support the calculation of this statistic.

The contract's statement that a count is empty only where flagged is an observation, not a codebook quote.
Observed: 2022-2024 '-' also sits beside numbers; 2025-2026 flags never sit beside an m1/m3/m4 number; m2 '-' sits
beside a number in 2022-2024.

## #216 empty count with no flag
Still 0 for m1, m2, m3, m4 in every year (last query above).

Fixtures: found by wrapping quality.measure with a pytest plugin (scripts/emptyflag_plugin.py) and running the 49
non-source, non-network test files that mention NNDSS (all completed). Files whose loads trip one of the three rules:
tests/smoke/test_c_auris_journey.py and test_prior_work_journey.py (rows from tests/smoke/fixtures.py nndss():
m4 omitted with no flag, m2 too), tests/test_compare_publications.py (compare_publications_helpers.py),
tests/test_discrepancy_worksheet.py, tests/test_gbd_relationship.py, tests/test_golive.py,
tests/test_nndss_case_status.py, tests/test_non_additive.py, tests/test_qualified_answers.py,
tests/test_raw_layer.py, tests/test_real_contracts.py (real_contracts_helpers.py nndss(): m4 always None, no flag),
tests/test_release_blockers.py, tests/test_vocab_routing.py. (Counts are per evaluation, not distinct rows.)
tests/fixtures/transform: the LATEST NNDSS weekly load (…000000000002, 15 rows) and the annual-tables fixture have
NO unflagged empties; only the older load 20260101T000000Z-000000000001 (1 row) has m3 and m4 empty unflagged.
The test_source_*.py files were not run with the plugin.

Note: the issue's reason (an error rule blocks these loads) is out of date. A failed error rule no longer holds a
copy (#243); raising the three rules to error would only change the caveat wording and the dbt severity.

## #307 C. auris labels
Query (q435.py): SELECT year,label,count(DISTINCT week),min(week),max(week) FROM t GROUP BY ALL
Result: clinical 2022 52, 2023 52, 2024 52, 2025 53, 2026 50 weeks (all weeks). Screening: absent in 2022, then
all weeks 2023-2026. No other label contains 'auris'.

Exact-label readers:
- transform/models/flag/flag_cauris_clinical_screening_swap.sql: literals in WHERE and in the two filters.
- contract notIncidence, notIncidenceLabel, incidenceCounterpart (registry.Dataset.not_incidence*), read by
  analysis.py (not_incidence_note, caveats, counterpart_series) and query.not_incidence_caveats (query_sql).
- Also keyed on the exact labels, not named in the rule's description: the catalog entries for
  C. auris: conditions.labels, condition_caveats, gbd.causes (catalog/cdc_nndss_weekly.yaml), semantic series
  filters (semantic/cdc_nndss_weekly.yaml), contract caseStatusByCondition, caseDefinitions, gbdScope, and the
  context verifiedStatements.

The rule counts distinct labels over the WHOLE load (2022 onward). A rename from some new week on leaves both old
labels in history, so the count stays 2 and the rule does NOT fire. (The 2026 Salmonella Paratyphi flip at week 10
shows CDC does rename mid-year.) It fires only if the old spelling vanishes from all years.

What a clinician is told if every screening row were renamed (scripts/rename.py, synthetic smoke lake; full output
rename_out.txt):
- get_series 'Candida auris, screening': an EMPTY table, with NO data-check warning and no weekly caveats.
- get_rate 'Candida auris, screening': only clinical rows, still with the note that "the figure for clinical is
  beside it" and the screening label text, but no screening row and NO data-check warning.
- get_series 'Candida auris': clinical rows plus the warning "A data check on this source gave a warning: Both C.
  auris labels ... (it should equal 2; this copy measured 1)".
- get_series for the new name 'Candida auris, screening cases': CLINICAL rows (the new label is not catalogued).
- query_sql sees the renamed rows and carries the warning. Because the rows are not mapped to any series, no
  unlabelled screening rate comes from the series tools. flag_unmapped_labels would list the new label.
So the contract description's "screening rates would lose their label" is not what the series tools do; the rows
disappear from them.

Error severity today: it only qualifies. quality.py QualityReport.blocking holds only for a check that never ran,
a rule error, an unevaluated error rule, or no rows; store._promote uses that. release_gate.py: "an error-severity
test ran and failed: recorded, qualifies the release, never holds it (ADR 0018, #243)". This SQL rule always returns
a number, so error would not hold. ADR 0018 (the table) says the same; its Consequences paragraph still says a failed
error rule holds (stale). ADR 0024 concerns go-live eval checks and leaves the never-ran block unchanged.

## #321 Total labels vs parts
Queries (q321.sql, q321b.sql):

```sql
SELECT label, year, count(*) n, count(m1), count(m3), min(week), max(week) FROM t WHERE label ILIKE 'Coccidio%' OR label ILIKE 'Novel Influenza%' OR label ILIKE 'Q fever%' GROUP BY 1,2 ORDER BY 1,2;
CREATE OR REPLACE TEMP TABLE parts AS SELECT * FROM (VALUES ('Coccidioidomycosis, Total','Coccidioidomycosis, Confirmed','Coccidioidomycosis, Probable'),('Coccidioidomycosis, total','Coccidioidomycosis, Confirmed','Coccidioidomycosis, Probable'),('Novel Influenza A virus infections, Total','Novel Influenza A virus infections, Confirmed','Novel Influenza A virus infections, Probable'),('Q fever, Total','Q fever, Acute','Q fever, Chronic')) v(tot,p1,p2);
CREATE OR REPLACE TEMP TABLE cmp AS SELECT p.tot, m.col, m.states, m.year, m.week, m.v AS total, a.v part1, b.v part2 FROM parts p JOIN (SELECT states,year,week,label,'m1' col,m1 v FROM t UNION ALL SELECT states,year,week,label,'m3',m3 FROM t) m ON m.label=p.tot LEFT JOIN (SELECT states,year,week,label,'m1' col,m1 v FROM t UNION ALL SELECT states,year,week,label,'m3',m3 FROM t) a ON a.label=p.p1 AND a.states=m.states AND a.year=m.year AND a.week=m.week AND a.col=m.col LEFT JOIN (SELECT states,year,week,label,'m1' col,m1 v FROM t UNION ALL SELECT states,year,week,label,'m3',m3 FROM t) b ON b.label=p.p2 AND b.states=m.states AND b.year=m.year AND b.week=m.week AND b.col=m.col;
SELECT tot, col, year, count(*) total_rows, count(*) FILTER (total IS NULL OR part1 IS NULL OR part2 IS NULL) left_out, count(*) FILTER (total=part1+part2) equal, count(*) FILTER (total<>part1+part2) mismatch, count(*) FILTER (total>part1+part2) total_bigger, count(*) FILTER (total<part1+part2) total_smaller, min(total-part1-part2) FILTER (total<>part1+part2) mind, max(total-part1-part2) FILTER (total<>part1+part2) maxd, median(abs(total-part1-part2)) FILTER (total<>part1+part2) med FROM cmp GROUP BY ALL ORDER BY 1,2,3;
SELECT tot,col,year,week,states,total,part1,part2 FROM cmp WHERE total<>part1+part2 QUALIFY row_number() OVER (PARTITION BY tot,col ORDER BY abs(total-part1-part2) DESC, year, week, states)<=3 ORDER BY 1,2;
-- excluded rows where total has a number but a part has none
SELECT tot, col, count(*) FILTER (total IS NOT NULL AND (part1 IS NULL OR part2 IS NULL)) total_num_part_blank, count(*) FILTER (total IS NOT NULL AND (part1 IS NULL OR part2 IS NULL) AND total <> coalesce(part1,0)+coalesce(part2,0)) not_equal_even_taking_blank_as_zero, count(*) FILTER (total IS NULL AND (part1 IS NOT NULL OR part2 IS NOT NULL)) total_blank_part_num FROM cmp GROUP BY ALL ORDER BY 1,2;
```


Results (equal / mismatch among rows where total and both parts have numbers; "left out" = any of the three blank):

| Total label | col | year | equal | mismatch | left out |
|---|---|---|---|---|---|
| Coccidioidomycosis, total | m1 | 2023 / 2024 | 138 / 158 | 0 / 0 | 3502 / 3482 |
| Coccidioidomycosis, total | m3 | 2023 / 2024 | 943 / 1025 | 2 / 4 | 2695 / 2611 |
| Coccidioidomycosis, Total | m1 | 2025 / 2026 | 132 / 129 | 0 | 3578 / 3371 |
| Coccidioidomycosis, Total | m3 | 2025 / 2026 | 1313 / 1155 | 0 | 2397 / 2345 |
| Novel Influenza A, Total | m1, m3 | 2025, 2026 | 0 | 0 | ALL (Probable never has a number) |
| Q fever, Total | m1 | 2022-2026 | 8, 26, 8, 9, 5 | 0 | rest |
| Q fever, Total | m3 | 2022-2026 | 425, 636, 780, 494, 549 | 0 | rest |

All 6 mismatches (total - confirmed - probable):
- 2023 wk39 TOTAL 12663 vs 12510+151 (+2); 2023 wk40 TOTAL 13083 vs 12923+158 (+2)
- 2024 wk24 MINNESOTA 34 vs 8+25 (+1), WEST NORTH CENTRAL 60 vs 25+34 (+1), US RESIDENTS 11340 vs 11215+124 (+1),
  TOTAL 11341 vs 11216+124 (+1)
Diagnostic only (blank read as 0, not for the registry): with a numbered total and a blank part, all equal except
Coccidioidomycosis m3 2023 wk39 and wk40 NON-US RESIDENTS (total 2, both parts blank). Novel Influenza Total always
equals Confirmed where Total is numbered. Q fever m3 has 12 rows with a part numbered and a blank total (2022 weeks
2-4: Louisiana, West South Central, US Residents, Total).

## #591 heading vs the jurisdictions printed under it
Queries (q591.sql, q591b.sql; heading = last_value(location2 IGNORE NULLS) OVER (PARTITION BY year,week,label ORDER BY sort_order)):

```sql
CREATE OR REPLACE TABLE pr AS SELECT *, last_value(location2 IGNORE NULLS) OVER (PARTITION BY year,week,label ORDER BY sort_order ROWS UNBOUNDED PRECEDING) heading FROM t;
SELECT upper(heading) heading, list(DISTINCT upper(location1) ORDER BY upper(location1)) kids FROM pr WHERE location1 IS NOT NULL GROUP BY 1 ORDER BY 1;
CREATE OR REPLACE TABLE lng AS SELECT year,week,label,heading,states,location1,location2,'m1' col, m1 v, m1_flag f FROM pr UNION ALL SELECT year,week,label,heading,states,location1,location2,'m3', m3, m3_flag FROM pr;
CREATE OR REPLACE TABLE g AS SELECT year,week,label,col,heading, max(v) FILTER (location2 IS NOT NULL) h, max(f) FILTER (location2 IS NOT NULL) hf, count(*) FILTER (location1 IS NOT NULL) nk, count(v) FILTER (location1 IS NOT NULL) nnum, count(*) FILTER (location1 IS NOT NULL AND v IS NULL AND f='-') ndash, count(*) FILTER (location1 IS NOT NULL AND v IS NULL AND (f IS NULL OR f<>'-')) nother, coalesce(sum(v) FILTER (location1 IS NOT NULL),0) s, string_agg(DISTINCT f) FILTER (location1 IS NOT NULL AND v IS NULL AND f<>'-') otherflags FROM lng GROUP BY ALL HAVING count(*) FILTER (location1 IS NOT NULL)>0;
CREATE OR REPLACE TABLE g2 AS SELECT *, CASE WHEN nnum=nk THEN 'A all children numbered' WHEN nother=0 AND nnum>0 THEN 'B numbers and dash only' WHEN nother=0 THEN 'C all children dash' WHEN nnum>0 THEN 'D some U/N etc, some numbers' ELSE 'E U/N etc, no numbers' END sit FROM g;
SELECT col, sit, count(*) groups, count(*) FILTER (h IS NOT NULL) heading_numbered, count(*) FILTER (h=s) equal, count(*) FILTER (h IS NOT NULL AND h<>s) differs, count(*) FILTER (h>s) heading_bigger, count(*) FILTER (h<s) heading_smaller, count(*) FILTER (h IS NULL) heading_blank, count(*) FILTER (h IS NULL AND s>0) blank_but_kids_pos FROM g2 GROUP BY ALL ORDER BY 1,2;
SELECT col, year, count(*) groups, count(h) heading_numbered, count(*) FILTER (h<>s) differs, count(*) FILTER (nnum=nk) all_num, count(*) FILTER (nnum=nk AND h IS DISTINCT FROM s) all_num_not_equal, count(*) FILTER (nother=0) num_or_dash, count(*) FILTER (nother=0 AND h IS NOT NULL AND h<>s) num_or_dash_differs, count(*) FILTER (nother=0 AND nnum>0 AND h IS NULL) num_or_dash_heading_blank FROM g2 GROUP BY ALL ORDER BY 1,2;
SELECT col, sit, year, week, label, heading, h, hf, s, nk, nnum, otherflags FROM g2 WHERE h IS NOT NULL AND h<>s QUALIFY row_number() OVER (PARTITION BY col,sit ORDER BY abs(h-s) DESC, year,week,label,heading)<=3 ORDER BY col,sit;
SELECT col, sit, year, week, label, heading, h, hf, s, nk, nnum, otherflags FROM g2 WHERE h IS NULL AND s>0 ORDER BY col,year,week,label LIMIT 10;
SELECT col, count(*) differs, count(DISTINCT label) labels, min(h-s), max(h-s), median(abs(h-s)) FROM g2 WHERE h<>s GROUP BY 1;
SELECT col, label, count(*) n FROM g2 WHERE h<>s GROUP BY ALL ORDER BY n DESC LIMIT 10;
-- top levels
CREATE OR REPLACE TABLE top AS SELECT year,week,label,col, max(v) FILTER (upper(replace(states,'.',''))='US RESIDENTS') usr, coalesce(sum(v) FILTER (location1 IS NOT NULL AND upper(heading)<>'US TERRITORIES'),0) jur, count(*) FILTER (location1 IS NOT NULL AND upper(heading)<>'US TERRITORIES' AND v IS NULL AND (f IS NULL OR f<>'-')) jur_other, count(*) FILTER (location1 IS NOT NULL AND upper(heading)<>'US TERRITORIES' AND v IS NULL) jur_blank, max(v) FILTER (upper(states)='TOTAL') tot, coalesce(sum(v) FILTER (upper(states) IN ('US RESIDENTS','U.S. RESIDENTS','US TERRITORIES','U.S. TERRITORIES','NON-US RESIDENTS','NON-U.S. RESIDENTS')),0) three, count(*) FILTER (location2 IS NOT NULL AND upper(states) IN ('US RESIDENTS','U.S. RESIDENTS','US TERRITORIES','U.S. TERRITORIES','NON-US RESIDENTS','NON-U.S. RESIDENTS') AND v IS NULL AND (f IS NULL OR f<>'-')) three_other FROM lng GROUP BY ALL;
SELECT col, year, count(usr) usr_num, count(*) FILTER (usr<>jur) usr_ne_jur, count(*) FILTER (usr<>jur AND jur_other=0) usr_ne_jur_dash_only, count(*) FILTER (jur_blank=0 AND usr IS DISTINCT FROM jur) allnum_ne, count(tot) tot_num, count(*) FILTER (tot<>three) tot_ne, count(*) FILTER (tot<>three AND three_other=0) tot_ne_dash_only, count(*) FILTER (usr IS NULL AND jur>0) usr_blank_jur_pos FROM top GROUP BY ALL ORDER BY 1,2;
SELECT DISTINCT states FROM t WHERE location2 IS NOT NULL ORDER BY 1;
```


Results, all weeks (groups = year, week, label, heading with children):
- Differences exist ONLY in MMWR 2023 week 12 (the alphabetical week): m1 153, m3 391 groups differ; 119 / 213 have
  a blank heading with positive children. All other weeks and years: 0 differences.

Excluding 2023 week 12 (heading numbered / equal / differs):
| situation of children | m1 | m3 |
|---|---|---|
| all have a number | 1,985 / 1,985 / 0 | 34,738 / 34,738 / 0 |
| numbers and '-' only | 48,219 / 48,219 / 0 | 95,739 / 95,739 / 0 |
| some U/N etc plus some numbers | 11,612 / 11,612 / 0 | 25,893 / 25,893 / 0 |
| all '-' (199,974 m1, 119,701 m3 groups) | heading never numbered | heading never numbered |
| U/N etc, no numbers (37,200 / 22,919) | heading never numbered | heading never numbered |
So it holds exactly in EVERY flag situation: whenever any child has a number, the heading is numbered and equals the
sum of the numbered children; when none has, the heading is blank (flag '-' or U). Heading blank flags: '-' or U only.
- US RESIDENTS = sum of the non-territory jurisdictions (US RESIDENTS has no rows printed directly under it) and
  TOTAL = US RESIDENTS + US TERRITORIES + NON-US RESIDENTS: 0 mismatches in 2022, 2024, 2025, 2026. 2023 mismatches
  are US RESIDENTS only (m1 34, m3 67), all in week 12; TOTAL has 0 mismatches in all years.
- Week 12 itself: using the division membership from every other week, its division sums also match (m1 210 and m3
  516 numbered headings, 0 differ), so the values are right and only the order is wrong.
A rule written as proposed (by printed heading) would warn on 2023 week 12 and nowhere else.

## #751 uniqueness
```sql
SELECT count(*) FROM (SELECT states,year,week,label FROM t GROUP BY ALL HAVING count(*)>1);            -- 0
SELECT count(*) FROM (SELECT sk(states),year,week,label FROM t GROUP BY ALL HAVING count(*)>1);        -- 0
```
sk(s) = upper(trim(s)) with dots removed and 'COMMONWEALTH OF NORTHERN MARIANA ISLANDS' -> 'NORTHERN MARIANA ISLANDS'
(the states_key expression of int_cdc_nndss_weekly). No repeats either way (also none with trimmed, lowercased
label). 140 raw area spellings become 70 keys; no year has two spellings of one key.

## #435 labels
Query (q435.py): SELECT year,label,count(DISTINCT week),min(week),max(week) FROM t GROUP BY ALL, then set comparisons.

```python
import duckdb, re, itertools

c = duckdb.connect("n.duckdb")
rows = c.execute("SELECT year,label,count(DISTINCT week),min(week),max(week) FROM t GROUP BY ALL").fetchall()
years = {}
for y, l, n, a, b in rows:
    years.setdefault(y, {})[l] = (n, a, b)
tf = lambda s: " ".join(s.split()).casefold()  # trimmed, inner spaces collapsed, casefold
tc = lambda s: s.strip().casefold()  # trim + casefold only
sk = lambda s: re.sub(r"[^a-z0-9]+", "", s.lower())  # letters and digits
print(
    "raw labels with edge/double whitespace:",
    sorted({l for d in years.values() for l in d if l != " ".join(l.split())}),
)
print("\nSAME letters+digits, different text (all years):")
g = {}
for y, d in years.items():
    for l in d:
        g.setdefault(sk(l), {}).setdefault(l, []).append(y)
for k, v in g.items():
    if len(v) > 1:
        print(
            {repr(l): sorted(ys) for l, ys in v.items()},
            "trim+casefold equal" if len({tc(l) for l in v}) == 1 else "NOT equal by trim+casefold",
            "| collapsed-space equal" if len({tf(l) for l in v}) == 1 else "",
        )
print("\nwithin one year:")
for y, d in sorted(years.items()):
    h = {}
    for l in d:
        h.setdefault(sk(l), []).append(l)
    for v in h.values():
        if len(v) > 1:
            print(y, [(l, d[l]) for l in v])
print("\nconsecutive years:")
for y in range(2022, 2026):
    a, b = set(years[y]), set(years[y + 1])
    gone = sorted(a - b)
    new = sorted(b - a)
    print(f"\n{y}->{y + 1}: in {y} not {y + 1} ({len(gone)}):")
    [print("  ", repr(l), years[y][l]) for l in gone]
    print(f"in {y + 1} not {y} ({len(new)}):")
    [print("  ", repr(l), years[y + 1][l]) for l in new]
    for x in gone:
        for z in new:
            if sk(x) == sk(z):
                print(
                    "  PAIR",
                    repr(x),
                    repr(z),
                    "trim+casefold"
                    if tc(x) == tc(z)
                    else "collapsed"
                    if tf(x) == tf(z)
                    else "punctuation only",
                )
print("\nlabels missing some weeks of their year (first 40):")
mw = {2022: 52, 2023: 52, 2024: 52, 2025: 53, 2026: 50}
out = [(y, l, v) for y, d in sorted(years.items()) for l, v in d.items() if v[0] != mw[y]]
print(len(out))
[print(" ", o) for o in out[:40]]
for l in ("Candida auris, clinical", "Candida auris, screening"):
    print(l, {y: d.get(l) for y, d in sorted(years.items())})
print([l for l in {l for d in years.values() for l in d} if "auris" in l.lower()])
```

Output:

```text
raw labels with edge/double whitespace: ['Arboviral diseases, Jamestown Canyon  virus disease', 'Arboviral diseases, La Crosse  virus disease']

SAME letters+digits, different text (all years):
{"'Salmonella Paratyphi infection'": [2022, 2023, 2024, 2026], "'SalmonellaParatyphi infection'": [2025, 2026]} NOT equal by trim+casefold
{"'Hepatitis, B, acute'": [2022, 2023], "'Hepatitis B, acute'": [2023]} NOT equal by trim+casefold
{"'Coccidioidomycosis, total'": [2023, 2024], "'Coccidioidomycosis, Total'": [2025, 2026]} trim+casefold equal | collapsed-space equal

within one year:
2023 [('Hepatitis B, acute', (5, 45, 49)), ('Hepatitis, B, acute', (52, 1, 52))]
2026 [('SalmonellaParatyphi infection', (9, 1, 9)), ('Salmonella Paratyphi infection', (41, 10, 50))]

consecutive years:

2022->2023: in 2022 not 2023 (3):
   'Carbapenemase-producing carbapenem-resistant Enterobacteriaceae' (52, 1, 52)
   'Coccidioidomycosis' (52, 1, 52)
   'Rabies, Animal' (52, 1, 52)
in 2023 not 2022 (11):
   'Candida auris, screening' (52, 1, 52)
   'Carbapenemase-Producing Organisms (CPO), Total' (52, 1, 52)
   'Coccidioidomycosis, Confirmed' (52, 1, 52)
   'Coccidioidomycosis, Probable' (52, 1, 52)
   'Coccidioidomycosis, total' (52, 1, 52)
   'Hepatitis A, Confirmed' (5, 45, 49)
   'Hepatitis B, acute' (5, 45, 49)
   'Hepatitis B, perinatal, Confirmed' (5, 45, 49)
   'Hepatitis C, perinatal, Confirmed' (5, 45, 49)
   'Melioidosis' (52, 1, 52)
   'Varicella disease' (5, 45, 49)

2023->2024: in 2023 not 2024 (10):
   'Ehrlichiosis and Anaplasmosis, Anaplasma phagocytophilum infection' (52, 1, 52)
   'Ehrlichiosis and Anaplasmosis, Ehrlichia chaffeensis infection' (52, 1, 52)
   'Ehrlichiosis and Anaplasmosis, Ehrlichia ewingii infection' (52, 1, 52)
   'Ehrlichiosis and Anaplasmosis, Undetermined ehrlichiosis/anaplasmosis' (52, 1, 52)
   'Hepatitis B, acute' (5, 45, 49)
   'Hepatitis B, perinatal infection' (52, 1, 52)
   'Hepatitis C, perinatal infection' (52, 1, 52)
   'Hepatitis, A, acute' (52, 1, 52)
   'Hepatitis, B, acute' (52, 1, 52)
   'Varicella morbidity' (52, 1, 52)
in 2024 not 2023 (9):
   'Cronobacter invasive infection, infants, Confirmed' (52, 1, 52)
   'Cronobacter invasive infection, infants, Probable' (52, 1, 52)
   'Hepatitis B, acute, Confirmed' (52, 1, 52)
   'Hepatitis B, acute, Probable' (52, 1, 52)
   'Hepatitis B, chronic, Confirmed' (52, 1, 52)
   'Hepatitis B, chronic, Probable' (52, 1, 52)
   'Hepatitis C, chronic, Confirmed' (52, 1, 52)
   'Hepatitis C, chronic, Probable' (52, 1, 52)
   'Mpox' (52, 1, 52)

2024->2025: in 2024 not 2025 (5):
   'Babesiosis' (52, 1, 52)
   'Coccidioidomycosis, total' (52, 1, 52)
   "Hansen's disease" (52, 1, 52)
   'Novel Influenza A virus infections' (52, 1, 52)
   'Salmonella Paratyphi infection' (52, 1, 52)
in 2025 not 2024 (7):
   'Coccidioidomycosis, Total' (53, 1, 53)
   "Leprosy (Hansen's disease)" (53, 1, 53)
   'Novel Influenza A virus infections, Confirmed' (53, 1, 53)
   'Novel Influenza A virus infections, Probable' (53, 1, 53)
   'Novel Influenza A virus infections, Total' (53, 1, 53)
   'SalmonellaParatyphi infection' (53, 1, 53)
   'Viral hemorrhagic fevers, Rift Valley fever virus' (53, 1, 53)
  PAIR 'Coccidioidomycosis, total' 'Coccidioidomycosis, Total' trim+casefold
  PAIR 'Salmonella Paratyphi infection' 'SalmonellaParatyphi infection' punctuation only

2025->2026: in 2025 not 2026 (1):
   'Dengue virus infections, Dengue-like illness' (53, 1, 53)
in 2026 not 2025 (3):
   'COVID-19-associated pediatric mortality' (50, 1, 50)
   'Oropouche, non-congenital' (50, 1, 50)
   'Salmonella Paratyphi infection' (41, 10, 50)

labels missing some weeks of their year (first 40):
7
  (2023, 'Hepatitis B, acute', (5, 45, 49))
  (2023, 'Hepatitis C, perinatal, Confirmed', (5, 45, 49))
  (2023, 'Hepatitis A, Confirmed', (5, 45, 49))
  (2023, 'Varicella disease', (5, 45, 49))
  (2023, 'Hepatitis B, perinatal, Confirmed', (5, 45, 49))
  (2026, 'SalmonellaParatyphi infection', (9, 1, 9))
  (2026, 'Salmonella Paratyphi infection', (41, 10, 50))
Candida auris, clinical {2022: (52, 1, 52), 2023: (52, 1, 52), 2024: (52, 1, 52), 2025: (53, 1, 53), 2026: (50, 1, 50)}
Candida auris, screening {2022: None, 2023: (52, 1, 52), 2024: (52, 1, 52), 2025: (53, 1, 53), 2026: (50, 1, 50)}
['Candida auris, screening', 'Candida auris, clinical']
```


Match on trimmed, case-folded text: only 'Coccidioidomycosis, total' / 'Total' (2024 to 2025). NOT matched:
'Salmonella Paratyphi infection' / 'SalmonellaParatyphi infection' (missing space; both in 2026: weeks 1-9 joined,
10-50 spaced) and 'Hepatitis, B, acute' / 'Hepatitis B, acute' (comma; both in 2023, the latter weeks 45-49). Two
labels carry a double space (Jamestown Canyon, La Crosse), consistently.

## #433 (area, label) with rows in Y+1 and none in Y
```sql
CREATE TABLE k AS SELECT sk(states) a, label, year, count(m4) n4 FROM t GROUP BY ALL;
SELECT n.year-1 y, count(*) pairs, count(*) FILTER (n4>0) with_m4_number FROM k n WHERE n.year>2022 AND NOT EXISTS
 (SELECT 1 FROM k c WHERE c.a=n.a AND c.label=n.label AND c.year=n.year-1) GROUP BY 1 ORDER BY 1;
```
| Y | pairs with no row in Y | with a prior-year NUMBER | labels with a number |
|---|---|---|---|
| 2022 | 770 (11 labels) | 316 | 7 |
| 2023 | 630 (9) | 121 | 2 |
| 2024 | 490 (7) | 152 | 5 |
| 2025 | 210 (3) | 48 | 2 |
Examples with numbers: 2022: Coccidioidomycosis, Confirmed and total (US Residents 17,612), Varicella disease,
Hepatitis A, Confirmed, Hepatitis B, acute; 2023: Hepatitis B, acute, Confirmed (2,212), Mpox; 2024:
Coccidioidomycosis, Total, Leprosy (Hansen's disease), Novel Influenza A Confirmed and Total, SalmonellaParatyphi
infection; 2025: Salmonella Paratyphi infection, Oropouche. The other pairs have only a flag in m4. Several are
spelling changes (#435), not new conditions.

## #516 mortality served as deaths
HEAD 2715d70 contains 5f0bf3b and 2a88935 (checked with merge-base). scripts/deaths.py (synthetic rows in both
sources, through the MCP server): get_series returns measure=deaths for 'Influenza-associated pediatric mortality'
(both sources), 'COVID-19-associated pediatric mortality' (weekly) and 'Varicella mortality' (annual), with no
measure and with measure='deaths'. With measure='cases' it returns the same rows headed "NOT EXACTLY WHAT WAS ASKED.
'<label>' is served here, but as deaths figures, not as cases ... these are not cases". Confirmed.
Live weekly labels: COVID-19 (2026 only) and Influenza mortality; no Varicella mortality in the weekly table.
Still missing against the issue: nothing functional. Open: maintainer confirmation of countsDeaths (openQuestions in
both contracts); the weekly catalog has no plain caveat saying the two labels are deaths (the annual one does).
get_rate and suggest_datasets were not exercised by me (tests/test_nndss_deaths.py passed in the run above).

## #299 part A (main vs checklist)
| Item | Status |
|---|---|
| COUR geographyBasis | done (contract customProperties geographyBasis) |
| caseStatusByCondition | done (clinical <=2022 confirmed+probable, 2023+ confirmed; screening 2023+) |
| CDC licence description quote | done (licence description; read 2026-12-17, newer wording than #27's) |
| 22-ID-05 as authoritativeDefinitions link | done (description and label column); general case-definition question stays open for other conditions, as expected |
| catalog revised caveat text from #27 | done in substance, reworded, not verbatim. #27's "never added to the CDC tracking page or AR Lab Network isolate counts" survives only as the softer cauris_sources_differ ("check how each counts"); its general "case status cannot be split" text is replaced by the longer case-status caveat |
| docs/sources/c-auris/* | NOT done: not on main (README.md, cdc_arpsp_arln_cauris.yaml, cdc_cauris_tracking_clinical.yaml exist only on refs/pull/27/head) |
| docs/sources/cdc-wonder.md | NOT done: not on main (same ref) |
| make contracts, make docs | done in 32f311b per its message; drift not re-run here (CI's check) |
Notes: the contract's m3/m4 open question still cites docs/sources/c-auris/ ("not in this branch"). The ARLN draft is
superseded by catalog/cdc_arln_cauris.yaml; the tracking page is still not catalogued. #27's cdc-wonder.md says the
API refuses sub-national queries (tested 2026-11-24; not re-tested).

## Not checked
- No dbt build on the live data; place_level and rule results are recomputed with my own SQL.
- CDC's Reader's Guide PDF was not read for flag rules.
- test_source_*.py and tests/integration were not run with the plugin; make contracts/docs drift not re-run.
- Rename behaviour used the synthetic smoke lake, whose annual-tables source is not loaded.
