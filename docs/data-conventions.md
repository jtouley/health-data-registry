# Data conventions

How to read the numbers this tool gives you: what kind of number each one is, how final it is, what an empty cell
means, how places and years are named, and how to set them beside GBD. Every rule here comes from a source's
contract (see [What a contract is](#where-these-rules-come-from)) or a recorded maintainer decision, not from
Claude's judgement.

**Contents:** [Show everything](#show-everything-qualify-dont-decide) · [Measures](#measures-never-mixed) ·
[Final and provisional](#final-and-provisional) · [Empty cells](#empty-cells-suppression-and-missing-codes) ·
[Uncertainty](#uncertainty) · [Places](#places) · [Years and weeks](#years-and-weeks) ·
[Age standardisation](#age-standardisation) ·
[Case definitions](#case-definitions) · [Using it with GBD](#using-it-with-gbd) ·
[Where these rules come from](#where-these-rules-come-from)

## Show everything; qualify, don't decide

The rule every answer follows ([ADR 0018](adr/0018-show-everything-qualify-dont-decide.md), the maintainer's
decision of 27 Nov 2026). You see all the data and make the judgement; the tool tells you what each number is and
what it leaves out.

- **Every row the publisher sent comes back,** each with its flag and what the flag means: `-` (not reported,
  never turned into 0), suppressed cells, total rows, catchment areas, screening counts.
- **Any figure you ask for is worked out:** a sum, a rate, a trend.
- **Where the source's contract or a data check says a figure may mislead,** the answer says so in plain words
  and, where there is one, puts the figure without that problem beside it. The tool doesn't say which figure is
  right; you choose. For example:
  - "this adds the US total row to the states; without it: N";
  - "weekly counts undercount the year; CDC's year-to-date figure: N";
  - "catchment area only; the state population overstates the denominator";
  - "screening detections, not incidence".
- **Every such note names where it comes from:** a rule in the source's contract, the publisher's own
  file, or a recorded finding.
- **Gaps are data.** What is missing, suppressed or covers only part of a place is something you can ask about,
  for example for a paper on gaps in surveillance data.
- **Published uncertainty ranges always come back.**
- **A copy of the data whose checks never ran is never used.** The tool won't let a number look checked when it
  wasn't.

Every empty cell, NNDSS's `-` included, comes back empty with its flag and never as 0. The sums, the rates and the
checks below are worked out with their notes.

**A check that fails does not hold data back.** The new copy is used and published, and answers from it carry a
note that says what the check found. A copy with no rows, or one whose checks could not all run, is not used: you
get no refusal, the tool keeps answering from the copy before it, and the fetch time in each answer's provenance
line says how old that copy is.

## Measures, never mixed

Every row says which kind of number it is, in its `measure` column. There are four kinds:

| Measure | What it is | Example source | Does a sum mean anything? |
|---|---|---|---|
| `cases` (a count) | Cases reported to a health department, as the publisher counted them | NNDSS weekly tables | Yes, across places, as long as the publisher's total rows aren't in it |
| `rate` | Cases per 100,000 population, as the publisher worked it out | RESP-NET hospitalisation rates; HAICViz C. diff rates | No |
| `percent` | A share, such as percent of isolates resistant | NHSN antimicrobial resistance | No |
| `estimate` | A modelled value, not a count of reported cases | WHO tuberculosis incidence; WHO new HIV infections | No |

- **Sums.** A sum you ask for is worked out, with a note when it may mislead:
  - A `query_sql` sum that takes in a publisher's total rows (the US totals, regional rows) says so, citing the
    contract's `totalRows`, and gives the same sum without them in a column beside it (`…_without_total_rows`).
    `get_series` adds only the places it names, so its sums never take in a total row unasked.
  - A sum that meets a count with no number adds the reported values only and says how many had none (in
    `get_series`, the row's `period_status`; in `query_sql`, the column `…_values_with_no_number`). The empty
    values are never counted as 0, and a sum with no reported value at all stays empty. A `query_sql` that
    replaces an empty value itself (`coalesce(m, 0)`) is answered, with a note that the query made that 0.
  - Rates, percents and estimates come back exactly as published, never added up or averaged. If more than one
    published figure matches a group you asked for, each comes back on its own row, with a note that they differ
    by a breakdown you didn't choose, and the row says which one it is; `describe_dataset` lists its values.
- **Measures never mix in one answer.** If a question matches series of different kinds (for example, a count from
  one source and a rate from another), the answer opens with a warning and the `measure` column tells them apart.
  A figure you ask for across measures comes back with a note that it is not a count, rate or estimate of
  anything.
- **A number the tool works out is labelled as such.** `get_rate` divides cases by Census population and returns
  `rate_per_100k` with `lower_95` and `upper_95`; every row of `get_rate`, `compare_rates`, `get_trend`,
  `age_adjust` and `check_signal` ends with a `computed` column saying it was computed here and how, so it can't
  be mistaken for a published rate.
- **Population is an estimate, too.** The denominator is the Census Bureau's estimate of the resident population on
  1 July (Vintage 2025, years 2020–2025). Each new vintage revises every earlier year, so a rate's denominator can
  change between releases. Census publishes no uncertainty for it.
- **Different rate types are different series.** RESP-NET publishes observed, age-adjusted and estimated rates;
  they are kept apart and never combined.

## Final and provisional

Recent surveillance counts change as late reports arrive. Every row from a running-total source carries a
`period_status`:

- **`provisional: as published at year end (through week N)`.** The year's own running total at its last week
  with a number (`observation_type` `year_end_ytd`). Late reports can still change it. Say "provisional" whenever
  you quote it.
- **`provisional: running total so far (through week N)`.** The year is still open: the total so far, not the
  year's count.
- **`incomplete: …`** The running total stops before the year's last week, so it is not the year's total and is
  never used as one.
- **CDC's revised provisional figure, from the next year's table** (`observation_type`
  `subsequent_year_restatement`). The following year's table gives its own figure for the same year, with the
  week it reaches. CDC doesn't say the two count the same thing, and for some states they differ a lot, so both
  are kept, as separate rows: this one never replaces or merges with the year-end figure, and neither is final
  until a domain reviewer approves them as the same count (`resolution_policy: require_domain_review`).

Rows read as published (a weekly percent, a rate) carry the status the publisher gives them. The contract records
where the publisher states it:

- **`provisional: the publisher marks this row "(provisional)"`.** The publisher marks provisional rows in a column
  of their own (NCHS's weekly percent of deaths, column "Is this data provisional"), and this row has the mark.
- **`not marked provisional: the publisher marks its provisional rows, and doesn't say an unmarked row is final`.**
  The same publisher left this row unmarked. It doesn't say an unmarked row is final, so neither does the tool.
- **`provisional: the publisher says of the whole dataset "All data are provisional and subject to change."`.**
  NREVSS test positivity has no per-row mark, but CDC says this of the whole table. Where it says so is in the
  source's provenance.
- **`the publisher marks no provisional or final status for this row`.** The publisher says neither.

- **`provisional: covers only through …`.** The publisher says this year's figure stops part way (AHEAD's 2026 HIV
  diagnoses run through June).
- **`provisional: the year had not ended when this figure was fetched`.** The publisher says nothing, but the year
  was still running, so its figure can't be the whole year's.

The analysis tools never fit a part year in a trend as a whole one. `get_trend` shows what was counted so far beside
the trend.

How NNDSS annual counts are read: the tool takes CDC's running year-to-date column at the last week published for
that year. Adding up weekly counts undercounts the year, because late reports land in the running total, not in
the week they happened: for Michigan in 2023, adding the weekly column gives 62 cases, the year-end running total
103. A sum of weekly counts across weeks is still worked out when asked, with that note, citing the semantic model
(weeks are non-additive), and CDC's year-to-date figure beside it: in a metric's own answer (developers: the metric
compiler), the column `year_to_date_at_last_week` (the year-to-date count at the last week asked for that has a
number), with the week it was read at and how many places had none; in `query_sql`, the note names the
year-to-date column to read at the year's last week. `get_series` reads each year at its last week already. A sum of year-to-date counts across weeks
says that it counts each case again in every later week. A `query_sql` sum across places that takes in CDC's
summary rows (the US totals, US territories combined and the nine census divisions) says so and gives the sum
without them beside it; Non-U.S. Residents is not a summary row and counts as its own bucket. A `query_sql` count,
largest or smallest value, average, product or rank across places gets the same note (with the figure without the
summary rows beside it, or the `WHERE` to leave them out for a rank). An average or product of weekly counts across
weeks gets the weekly-count note ([query_sql](tools.md#last-resort-query_sql)).

An empty NNDSS count flagged `-` is CDC's "no reported cases": the jurisdiction did not submit any cases (dataset
notes). It is read as **not reported**, the maintainer's declaration of 25 Nov 2026, which reverses the earlier
reading as a reported zero. It comes back empty, with the flag and its meaning beside it, and is **never counted
as 0**: no rate or trend point is worked out from it, and a sum that meets it adds the reported values only and
says how many had no number. `check_signal` adds up the weeks that have a number and names the weeks that don't.
In `get_series` and `query_sql` the flag and its meaning come back beside the empty value; `get_rate` and `get_trend` name the flag when they leave the year out.
Every other flag (`U` unavailable, `N` not reportable, `NN`, `NP`, `NC`) leaves the cell empty too.

Other sources:

- **NHSN antimicrobial resistance** and **HAICViz C. diff** are annual tables with no provisional flag.
- **RESP-NET** does not say in its metadata how far back recent weeks are revised; this is an open question in
  its contract, and `list_caveats` reports it.
- **WHO** re-estimates its whole tuberculosis and HIV series each year, so earlier years can change between releases.
  Cite the fetch date that comes with each row.

## Empty cells: suppression and missing codes

An empty value means the publisher marked it missing, not reported, not reportable or suppressed. **It is never a
zero**, and the tool never fills it in or back-calculates it. That includes a code the publisher's codebook
defines as "no reported cases" (NNDSS `-`): the cell stays empty, with its flag and that meaning beside it. It
comes back as a row, so you can count the gaps or study them.

| Source | What an empty cell can mean |
|---|---|
| NNDSS weekly | A flag explains it: `U` the jurisdiction could not send data; `N` not reportable there; `NN` not nationally notifiable; `NP` notifiable but not published; `NC` not calculated. A flag of `-` with an empty count is CDC's "no reported cases", read as not reported; it stays empty with the flag, never 0. |
| NHSN resistance | Resistant count and percent resistant are shown only when at least 20 isolates were tested; smaller cells are empty. |
| RESP-NET | Some estimated cumulative rates for the current season are published empty. |
| WHO tuberculosis | No value published for that country and year. |
| WHO new HIV infections | No value published for that place, year and sex. WHO publishes no row for the United States in this indicator, so a US question gets no rows. |

NNDSS's `-` is stored and returned as published (empty, with the flag). The maintainer declared on 25 Nov 2026
that it means not reported, never a zero; the declaration is in the contract.

## Uncertainty

- **Observed counts have no uncertainty interval.** A reported case count is what was reported, not an
  estimate. The tool says so with every count.
- **Published bounds are always kept** ([show everything](#show-everything-qualify-dont-decide)). Where a
  publisher gives lower and upper bounds, they come back in the `lower` and `upper` columns, next to the value.
  They are never dropped.
  - **NHSN:** 95% mid-P exact confidence intervals around percent resistant. They describe precision only.
  - **WHO tuberculosis** and **WHO new HIV infections:** WHO's low and high bounds around its estimate. Whether
    they are 95% intervals is not stated in WHO's data feed; this is an open question in each contract.
- **GBD values** (from the IHME GBD connector, not this tool) are modelled and come with 95% uncertainty
  intervals.
- **The analysis tools** (`get_rate`, `compare_rates`, `get_trend`, `age_adjust`, `check_signal`) return each
  number with a 95% interval and its method in one sentence, labelled as computed here.

## Places

One place is one place, whatever the publisher calls it. "Michigan", "MI", "MICHIGAN" and FIPS code 26 all mean
Michigan.

| Kind of place | How it is named | Used by |
|---|---|---|
| US nation | "United States" | NNDSS, NHSN, RESP-NET, GBD |
| US states, DC and Puerto Rico | Full name, two-letter postal code or two-digit state FIPS code | NNDSS, NHSN, RESP-NET |
| GBD location | The plain state name ("Michigan"), or "United States" for the nation: the names the IHME GBD connector accepts | `get_aligned_with_gbd` |
| Countries | ISO 3166-1 three-letter code (for example `NGA`, `IND`) | WHO |
| WHO regions, World Bank income groups, `GLOBAL` | As WHO labels them | WHO |

Place traps the tool reports with each answer:

- **NNDSS counts by state of residence.** Some CDC tracking pages count by the state of the facility, so their
  numbers can differ.
- **New York in NNDSS excludes New York City,** which is reported as its own area.
- **US RESIDENTS in NNDSS excludes territories;** the TOTAL row includes territories and non-US residents.
- **RESP-NET rates cover each site's catchment area,** not necessarily the whole state. "Overall" means all
  participating sites of that network combined, and the site list differs by network and season. A figure that
  sets a catchment count beside a whole state's population says so: "catchment area only; the state population
  overstates the denominator". Which counties each catchment covers, and when, is being recorded as data
  ([#223](https://github.com/jtouley/health-data-registry/issues/223)).
- **HAICViz C. diff covers the Emerging Infections Program catchment areas,** pooled across sites. It has no
  state-level values.
- **NHSN:** small territories are in the national figures but not shown as states; Puerto Rico is shown as a state
  but left out of regions.
- **WHO regions are not GBD regions.** Rows for regions, income groups and the globe are aggregates, not countries.
- **Out-Wayne County reports exclude the City of Detroit,** which has its own health department.

Population (Census): states, DC and counties, 2020–2025. The national figure is the 50 states plus DC; Puerto
Rico and the other territories are not in the file, so no rate is worked out for them. Connecticut is shown by its
nine planning regions, not its former counties. No case source publishes county values yet.

## Years and weeks

- **MMWR weeks and years (NNDSS).** CDC's epidemiological calendar. Weeks run 1 to 52, or 53 in a 53-week year
  such as 2025. An MMWR year can start a few days before or after 1 January, so it is close to, but not exactly,
  the calendar year.
- **Calendar years:** NHSN, HAICViz and WHO.
- **Respiratory seasons and week-ending dates (RESP-NET).** Weekly rows are dated by the week's end
  (`YYYY-MM-DD`); clinical outcome percents (ICU, ventilation, in-hospital death) are per season, not per week.
  A year asked of a date column means that whole calendar year.
- **GBD 2023 ends in 2023.** Observed years after 2023 have no GBD match.
- **Rates mix two calendars.** Case counts are by MMWR year; Census population is for 1 July of the calendar year.
  The two line up closely but not exactly.
- **Freshness.** Every row carries `retrieved_at`, the time the data was fetched from the publisher.

## Age standardisation

- **Crude by default.** Rates the tool works out are crude: cases divided by population, with no age adjustment.
- **Never compared with GBD's age-standardised rates.** GBD standardises to its own world standard population; CDC
  usually standardises to the 2000 US standard population. Rates standardised to different populations cannot be
  compared, and a crude rate cannot be compared with either.
- **RESP-NET's age-adjusted rates** are a separate series. Which standard population they use is not yet
  confirmed, so they must not be set beside GBD.
- `age_adjust` standardises directly to the 2000 US standard population, with gamma (Fay–Feuer) intervals as NCHS
  uses, and only where age-specific counts and populations exist (no loaded source has them yet).

## Case definitions

A case is whatever the publisher's case definition says it is, and a change in definition can make a trend look
like it rose or fell.

- **Everyday names.** If you ask by a common name ("Legionnaires' disease", "C. diff", "HIV infection"), the answer
  says which of the publisher's conditions the figures are for, and what that condition includes or leaves out.
  Legionnaires' disease, for example, comes back as Legionellosis, which also counts Pontiac fever.
- **NNDSS** counts follow the national surveillance case definitions (CSTE position statements, listed at
  [ndc.services.cdc.gov](https://ndc.services.cdc.gov/)). Case status is not a column, but some condition names
  carry it: 14 end in "Confirmed" and 11 in "Probable", each its own series. Five end in "Total". Three sit
  beside Confirmed and Probable series of the same condition: Coccidioidomycosis (under two spellings) and novel
  influenza A. "Q fever, Total" sits beside Acute and Chronic, which are subtypes rather than case statuses. The
  CPO total has no parts published. A "Total" reads, from CDC's label, as the total of the series beside it; that isn't checked
  against the counts, so adding it to them may count the same cases twice. Some names without a status sit beside
  status-named series of the same condition (for example "Coccidioidomycosis"), and whether they overlap isn't
  confirmed. Every other name doesn't say which statuses its count includes: read it as reported cases.
- **C. auris:** clinical cases and screening (colonisation) cases are separate series. Screening counts people
  found to carry *C. auris*, not new cases of disease (the NNDSS contract's `notIncidence`); its counts are always
  returned. A sum of clinical and screening counts, or a rate per 100,000 people from screening counts, comes
  back labelled "screening detections, not incidence", citing that declaration, with the clinical cases' rate beside it on its own row (the contract's
  `incidenceCounterpart`). Animal rabies works the same way: a rate from it is labelled as not a rate of disease
  in people.
- **RESP-NET** counts only laboratory-confirmed COVID-19, influenza and RSV hospitalisations.
- **NHSN** covers pathogens from healthcare-associated infections reported to NHSN (CLABSI, CAUTI and SSI). It is
  not all clinical isolates in a state. Some phenotypes count non-susceptible rather than strictly resistant
  isolates.
- **HAICViz** splits C. diff into healthcare-associated and community-associated by the EIP's epidemiologic
  classification; its exact definitions are not on data.cdc.gov and are an open question.
- **WHO** tuberculosis incidence covers new and relapse tuberculosis of all forms, including people with HIV.
- `describe_dataset` and `get_provenance` show the case definition where the contract records one. Where the
  contract records the year a definition took effect (`caseDefinitions`), `get_trend` splits the trend there and
  `compare_rates` says so; no real contract records one yet.

## What the publisher advises against

Some publishers say how their figures should not be used. CDC says non-neuroinvasive West Nile counts should not be
used to compare places or years, and AHEAD discourages putting 2020 in an HIV trend. `get_rate`, `compare_rates`,
`get_trend`, `age_adjust` and `check_signal` still give the figure, and say so in one sentence with the publisher's
own words. The sentence comes only when it bears on the question. A comparison gets advice about what it compares:
places, or years. A rate for one place and year gets both, because it is usually read beside other places and years.
Advice about 2020 comes only when 2020 is in the answer. Where the publisher points to a better series, its figure
is shown beside the first in `get_rate`, `compare_rates` and `get_trend`.

Each source's semantic model declares this once (`publisher_advice`): the uses it limits (places, years, trend), the
series, conditions or years it covers, the quote and where it is published. Years read from one file are tied to that
file, and a rule such as "incomplete until 12 months after the year ended" follows from when the copy was fetched.

## What a source's contract says about using it

Some contracts carry a `context` block: how to use the source, what not to do with its figures, and questions it can
answer with a checked query. `describe_dataset` shows all of it, and sends a question about a count or rate by place
and year to `get_series` first, because that also gives any later figure the publisher printed for the same year. A
constraint that no other note in an answer already says can also travel with the figures: the semantic model names it
in `constraint_notes`, beside `publisher_advice`. `get_series`, `get_aligned_with_gbd`, `compare_publications` and the
analysis tools then say it once, in the contract's words. For example, a Legionellosis count from NNDSS says that it
also counts Pontiac fever and extrapulmonary legionellosis. It never changes or withholds a figure.

Each `constraint_notes` item names the constraint's id and, like `publisher_advice`, the series or conditions it
covers (neither: every series). `beside_source` says it only when the answer also shows that source's figures.
`said_in_caveats` leaves it out of answers that already carry the source's caveats.
`said_with_synonyms` names condition synonyms whose own note says it: an answer leaves it out when it carries that
note. A name that doesn't exist fails the load. `query_sql` runs a query as written and carries no constraint.

## What the data checks found in a file

Each contract's rules run on every copy. What they find is said as a fact about the publisher's data, never as a
check that failed or warned. The semantic model's `data_findings` holds the sentence for a rule (`says`, with `{n}` for
the count, true whatever the count is) and the figures it is about: `metrics` or `conditions` of its series (neither:
every series), or `in_series: false` when no series reads them, so only `query_sql` says it. A rule with no sentence is
said in general words. `describe_dataset` lists every finding in the loaded copy, a column with no values included.

## Using it with GBD

This tool never calls GBD, never copies it, and never says which number is "right". It labels observed rows with
GBD's place and cause names so you can set them beside what the IHME GBD connector returns.

The registry matches each condition to the GBD cause that looks closest (the table below). A match names where to
look in GBD. It doesn't mean that the two count the same infections, which is what rule 4 checks.

Follow these rules:

1. **Never compare age-standardised rates across standards.** GBD uses its world standard; CDC uses US 2000.
   Rates from `get_rate` are crude.
2. **Don't mix GBD rounds.** All GBD values in a project come from GBD 2023.
3. **Counts are not estimates.** Observed rows have no uncertainty interval; GBD rows do. GBD's interval describes
   GBD's model, not the reported counts, so an observed value outside it doesn't show a real difference. Before
   reading anything into a gap, say how the two differ in case definition, testing, reporting and place.
4. **Compare only rows that can be compared.** Each `get_aligned_with_gbd` row has a note saying how it relates to
   GBD. Where it says "Possible GBD counterpart", set GBD's figure beside the observed one. Where it says it isn't
   yet known (for example, whether GBD's cause counts the same infections), you can run the call it gives, but show
   GBD's figure as unconfirmed and say what isn't known. Where it says "Background only", show GBD as background
   at most: the row's year is after GBD's last year, GBD's cause or pathogen is broader than the condition, GBD's
   lookup lacks the measure or the row covers only part of a place. Until a maintainer declares that a GBD cause counts the same infections as a condition, no
   row is a possible counterpart, so most notes say it isn't yet known.
5. **Pathogen shares don't add up to the cause total.** The crosswalk maps a condition to a GBD cause and pathogen
   pair, not to a fraction of a total.
6. **Sepsis isn't a GBD cause.** Map sepsis questions to the underlying infectious causes, and use the IHME
   connector's etiology tool for pathogens.
7. **Antimicrobial resistance:** keep deaths *attributable to* resistance and deaths *associated with* resistance
   separate. They are different GBD measures.
8. **Watch the place traps** listed under [Places](#places).

The crosswalk from each source's conditions to GBD names, as recorded in [`catalog/`](../catalog/):

| Condition (source) | GBD cause | GBD pathogen |
|---|---|---|
| C. auris, clinical and screening (NNDSS) | Other infectious diseases | Candida spp. |
| Legionellosis (NNDSS) | Lower respiratory infections | Legionella spp |
| Syphilis, primary and secondary; congenital (NNDSS) | Syphilis | |
| Tuberculosis (NNDSS) | Tuberculosis | |
| MRSA (NHSN) | Other infectious diseases | Staphylococcus aureus |
| Carbapenem-resistant Klebsiella (NHSN) | Other infectious diseases | Klebsiella pneumoniae |
| Carbapenem-resistant E. coli (NHSN) | Other infectious diseases | Escherichia coli |
| Carbapenem-resistant Enterobacter (NHSN) | Lower respiratory infections | Enterobacter spp |
| Carbapenem-resistant Acinetobacter (NHSN) | Other infectious diseases | Acinetobacter baumannii |
| Carbapenem-resistant Pseudomonas aeruginosa (NHSN) | Other infectious diseases | Pseudomonas aeruginosa |
| Influenza hospitalisations (RESP-NET) | Lower respiratory infections | Influenza |
| RSV hospitalisations (RESP-NET) | Lower respiratory infections | Respiratory syncytial virus |
| COVID-19 hospitalisations (RESP-NET) | COVID-19 | |
| C. difficile infection (HAICViz) | Diarrheal diseases | Clostridium difficile |
| Tuberculosis incidence (WHO) | Tuberculosis | |

`get_aligned_with_gbd` returns these names with each row, and the exact IHME GBD connector call to run next:
`get_multi_location_trend` for a cause, or `get_etiology` when the condition maps to a pathogen.

## Where these rules come from

Every fact that changes a number comes from the source's **contract**, never from a guess:

- **A data contract** is a reviewed file, one per source, that says what one row is, what each column means and
  its unit, which codes mean "missing", which rows are totals and what the publisher's own documentation says.
  Contracts follow the [Open Data Contract Standard (ODCS)](https://github.com/bitol-io/open-data-contract-standard),
  version 3.2.0, an open standard from the Bitol project at the Linux Foundation. Each one is checked against the
  standard's official schema before a change is accepted. They live in [`contracts/`](../contracts/).
- **A data product file** describes the open health data hub as a whole: which datasets it offers, under which
  licences, and who maintains it. It follows the
  [Open Data Product Standard (ODPS)](https://github.com/bitol-io/open-data-product-standard), from the same
  project: [`contracts/health-data-registry.odps.yaml`](../contracts/health-data-registry.odps.yaml), a draft.
  Each dataset on the hub is one of its "output ports", marked hosted or not, and points to that dataset's
  contract.
- A fact in a contract comes only from the publisher's own documentation, an exact fact about the file's
  structure, or a maintainer's reviewed note. Anything else is written down as an open question, and
  `list_caveats` shows it to you.
- **Every note that qualifies a number names its source:** the contract rule, the publisher's file or the
  recorded finding it comes from ([#225](https://github.com/jtouley/health-data-registry/issues/225)).
- **A copy of the data whose checks never ran is never used.** One that didn't run can't vouch for anything.
  What a check found is said as a fact about the data and holds nothing back
  ([What the data checks found](#what-the-data-checks-found-in-a-file)). See
  [Show everything](#show-everything-qualify-dont-decide).

**How every source is read is still a draft:** the project's maintainer hasn't checked how its figures are read
from the publisher's files (the figures themselves are the publisher's). Every answer says so in plain words, never
as a "contract" or a version number.
