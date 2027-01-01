# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project uses
[Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

Changes not yet in a release are in [changelog.d/](changelog.d/README.md), one file per change; `make changelog-preview` shows them together.

## [0.1.10] - 2027-01-01

### Added

- The OpenAlex lookup job builds a private table of citation counts and likely follow-on papers for the abstracts
  and case reports held. No answer shows it yet.
- `find_prior_work` and `suggest_datasets` give the exact call for Claude's OpenAlex connector when this collection's
  abstracts and case reports don't cover a question, or to find the paper that followed a meeting abstract, with a
  link to openalex.org for anyone without the connector.
- A helper, **Find papers beyond this tool's collection**. The setup guide, README and website recommend connecting
  OpenAlex beside PubMed.
- The registry asks OpenAlex for the later works of the first author of each conference abstract it holds, and
  scores them as possible follow-on papers in the private tier. No answer shows a match yet.
- The OpenAlex lookup job draws a dated, private sample of possible follow-on papers, from which the matching
  thresholds are measured with their error and miss rates.
- CDC's Medical Monitoring Project item tables, 2015 to 2022 cycles (`cdc_mmp_characteristics`): demographics,
  housing and income, care and treatment, STI testing, emergency and hospital use, depression and anxiety,
  smoking, alcohol and drug use, partner violence and prevention services among adults with diagnosed HIV.
- `pdf_table`'s titled mode keeps a declared heading over headings (`groups`) on the rows under it, and reads a
  declared heading with numbers in it ("past 12 months") as a heading.
- CDC's Medical Monitoring Project tables of met and unmet needs for services, 2015 to 2022 cycles
  (`cdc_mmp_services`): the percentage of adults with diagnosed HIV who received, or needed but did not receive,
  dental care, case management, mental health care, food, transportation, shelter or housing and other services.
- CDC's Medical Monitoring Project trend tables for the 2018 to 2022 cycles, and by cycle year back to 2015
  (`cdc_mmp_trends`): antiretroviral treatment, viral suppression, CD4 count, self-rated health, mental health,
  housing, unemployment, food insecurity and stigma among adults with diagnosed HIV, overall and by population
  group, as CDC's 2022 report printed them.
- Detroit Health Department yearly gonorrhea and hepatitis B cases and rates for Detroit and Michigan.
- A new source, `detroit_dhd_hiv_annual`: yearly rates of new HIV diagnoses and HIV deaths for Detroit and Michigan.
- A new source, `detroit_dhd_epi_demographics`: Detroit cases by age, sex, race and ethnicity for TB, chlamydia, gonorrhea, hepatitis B and C, syphilis and HIV, with the years each figure counts together. A count the chart marks as suppressed keeps the mark and gives no number.
- Detroit respiratory figures now include hospitalizations beside emergency department visits, and earlier
  seasons back to 2019-2020 (immunization weekly coverage and doses back to 2023-2024). The seasons come from the
  dashboard's own season list: an earlier one is read once, one that has just ended once more, and only the current
  one each week. Every respiratory row says its season.
- New sources: childhood MMR and varicella vaccination by Michigan Senate and House district, from MDHHS's
  legislative district dashboards (Immunizations tabs). Kept privately and never published. A district is asked for
  by its chamber and number ("Senate District 23").
- CDC's Medical Monitoring Project figures for adults with diagnosed HIV can now be asked by series for anxiety
  symptoms (mild, moderate and severe, 2015 to 2022), incarceration, eviction from housing and currently taking ART.

### Changed

- The website's "What's new" entries for 0.1.9 say what you can now ask, each with a question to paste into Claude.
- The website's "What's new" has its own page, linked at the top of every page.
- The hosted connector never reads a publisher while you wait. It answers from the registry's saved copy, with the
  date it was read. Where no copy is loaded yet it says so, gives the publisher's page and points to other sources.
- A county whose pages aren't loaded yet is named, and statewide rows beside it are called statewide. A year a
  source never covers is said to be outside it.
- A scheduled job loads a missing copy within a day, and a new release's copies are read before the server
  switches to it.
- In `find_prior_work`, doxy-PEP is tagged with sexually transmitted infections rather than HIV prevention, a search
  for doxy-PEP looks for those words and not every STI abstract, and antimicrobial stewardship is a condition tag.
- Detroit respiratory emergency visit and hospitalization shares are given as the percent the dashboard prints.
- The Detroit respiratory demographics and immunization figures are now kept as dated private reads, like the weekly
  ones, so each row says which read it came from.

### Fixed

- Coverage and rank columns named for birth (a birth dose) are read as figures about areas where a source's contract
  declares them, instead of holding the file back as if they were birth dates.
- A worksheet that no longer looks as the contract describes it is held back on its own; the rest of the file and
  the other files still load.
- A figure from a workbook that prints no date now says that its date is the day it was read.
- A row that is for no county is no longer treated as a county.
- The state report card's teen Tdap figure, which was left out before, is now given, and two figures now say which
  age group they are about.
- Rates for counts of young children are divided by the population of that age (under 1, 5, 15 or 18), not by
  all residents.
- Counts rated per live births (congenital syphilis, perinatal hepatitis, congenital rubella and Zika) are no longer
  divided by all residents; where CDC publishes its own rate per live births, that rate is the answer.
- `list_sources`, `search_datasets`, `suggest_datasets` and `describe_dataset` on the hosted connector give the read
  date and provenance of a source's saved copy, instead of saying it has not been fetched.
- Asking `get_series` for a group CDC's Medical Monitoring Project prints but the tool cannot yet ask for (men who
  have sex with men, people who inject drugs, and others) names the source and group and gives the `query_sql` call
  that reads it, instead of saying no source publishes it.
- A question that says "among", such as Tdap vaccination coverage among adults, finds its series instead of finding
  none.
- A suppression marker such as "<6" in a Tableau chart's `Measure Values` field is now read as a marker, as in
  other figure fields: the figure is left empty and the marker is kept beside it. The weekly contract check no
  longer reports that flag as missing.
- A question that names a legislative district and its state is no longer answered "no" by the source suggestions.
- A comparison where one side has no figure now says which, instead of saying the two sides share no period.
- "HIV dental care", "HIV patient navigation" and "HIV domestic violence" are answered. "dental care", "patient
  navigation", "interpreter services" and "transportation assistance" alone now point to the HIV question instead
  of answering with figures for adults with HIV.
- Asking "homelessness" or "viral suppression" alone now names the HIV question to ask instead.
- The question suggested after a refusal now always reads the figure it names, in plain words, without a
  database code or a doubled word.

## [0.1.9] - 2026-12-30

### Added

- CDC's AtlasPlus tuberculosis figures by state, 2000 to 2023, by race and ethnicity, sex, age group or U.S.-born
  status.
- CDC's AtlasPlus acute hepatitis A, B and C by state, 2000 to 2023, and for the United States by race and
  ethnicity, sex and age group. Name AtlasPlus in a hepatitis question, as in "acute hepatitis B from AtlasPlus".
- COVID-19 vaccine doses recorded in state immunization registries (CDC, `cdc_iis_covid_doses`): the number and
  share of people with at least one dose each season, by month, age group and jurisdiction, from 2023-24.
- Eight CDC tables from data.cdc.gov: COVID-19 test positivity by HHS region and enteric virus test positivity
  (NREVSS), preliminary COVID-19 and RSV burden estimates (ranges only, readable with `query_sql`),
  invasive pneumococcal disease by serotype, age group and ABCs site (1998-2024), weekly respiratory deaths by
  place of residence and age group (2020 to October 2023), and vaccination coverage among nursing home residents
  and health care personnel.
- The website's "Can I cite it?" answer now gives the tool's citation to copy, and the repository's citation file
  carries the version and release date.
- 2024 central line-associated bloodstream infection (CLABSI) standardized infection ratios by state, with their
  95% intervals (CDC's HAI Progress Report).
- Adjusted influenza vaccine effectiveness by season from 2004-05 (CDC's vaccine effectiveness studies page).
- MDHHS's immunization report cards (Michigan, its counties and Detroit) and its kindergarten, seventh grade and new
  entrant figures for each school building, kept in the registry's private store only. A county report card is checked
  against the all-counties workbook. The scheduled fill reads both.
- Michigan measles from MDHHS's redesigned dashboard: statewide cases, hospitalizations, deaths and outbreak cases
  by year; cases by week; cases by age group, hospitalization and vaccine status; and whether MDHHS lists each
  county as having community transmission, a contained outbreak or neither, with its MMR advice.
- MDHHS's Vaccine Preventable Disease Annual Summaries (`mdhhs_vpd_annual`): Michigan's yearly reported cases of
  pertussis, mumps, measles and other vaccine-preventable diseases, 1995-2014 and 2018-2025, from a private copy.
- CDC's Medical Monitoring Project reports for the 2015 to 2022 cycles (`cdc_mmp_by_group`): treatment, viral
  suppression, housing, mental health, stigma and other outcomes among adults with diagnosed HIV, by gender,
  age, race/ethnicity and sexual orientation, with CDC's unweighted respondent counts and 95% intervals.
- NHANES figures can be asked for by sex and age together ("HSV-2 in women aged 20-29"): get_series and get_rate read
  NCHS's own "Sex and age group" rows, under NCHS's labels (#807).
- Influenza vaccination coverage of pregnant women, by week, race and ethnicity and season (CDC's Vaccine Safety
  Datalink).
- A start page and a user guide for doctors, as web pages: what you can ask, real example answers about Michigan,
  how to add the tool to Claude, and what's new.
- The tuberculosis table by race and ethnicity says why a percentage isn't there: CDC's "--" means the data are not
  available, not zero (#823).
- Nine more World Health Organization indicators, by country and year, read from WHO when you ask and never
  stored: reported pertussis, diphtheria, yellow fever, new leprosy and congenital syphilis cases, reported human
  rabies deaths, and HPV, pneumococcal and Hib vaccine coverage. WHO's terms are shown with every answer.
- Flu vaccine doses recorded by state and local immunization registries, by season, month, age group and
  jurisdiction (CDC). The share is shown as published, a fraction from 0 to 1.

### Changed

- The STI data product's national port `sti_us_annual` is back to one row per infection and year; rates by sex and
  syphilis cases by stage and sex are their own ports, `sti_us_rates_by_sex` and `sti_us_syphilis_stage_cases` (#820).
- A blank cell in CDC's STI data files is kept and reported, not a failed build; a file that loses a whole column
  still fails (#822).
- AHEAD's state PrEP coverage above 100% no longer counts as a failed data check (#682).
- A `find_prior_work` answer with matching case reports now says how many were found, and that more may exist in the
  years it names as not loaded or read before the collection was widened.
- PubMed case reports are downloaded 200 at a time, so the whole set is read in far fewer requests. In a
  `find_prior_work` answer, a PubMed row's link is the record's own PubMed page, and `get_provenance` gives the address of the request
  behind its hash.
- A case report's original-language title and the other abstracts PubMed holds are kept and searched. Where there
  is no English title or main abstract, that one is shown and said to be what it is.
- A published expression of concern or correction is said beside the record type, as a retraction is.
- The two Census population sources keep the Bureau's files as sent, and declare one row per place and year as their
  key. Every population is the same (#162).
- get_series: a question that names a grouping and no one group ("tuberculosis by race", "Lyme disease by sex") now
  lists each group the publisher prints, beside the figure for everyone where it prints one, for sources that publish
  that split. A source with no such split keeps its figure, with a note saying so (#881).
- No GBD figure is offered beside HIV diagnoses, late or unknown-duration syphilis, or isolate counts, and the answer
  says why. AHEAD's estimated new HIV infections are now paired with GBD incidence, with the ages difference (#1302).
- No GBD figure is offered beside counts or rates of people living with HIV, for now (#1302).
- A GBD lookup beside reported cases says GBD's figure is modelled and includes people never diagnosed (#1302).
- `find_prior_work` finds the kinds of a general word: "fungal infection" also finds reports that name only
  Candida, Aspergillus or Cryptococcus, and the same for parasitic, mycobacterial, viral and bacterial infections.
- `get_aligned_with_gbd` puts an IHME GBD call on a row only where GBD's figure could be its counterpart. Every other
  call is listed once as background, with its rows and why; a pathogen gets GBD's pathogen lookup, never its parent
  cause (#1302).
  In `fmt="json"`, the `suggested_gbd_call` part is now `gbd_context`; the rows' column keeps its name.
- A provisional year is no longer called part of a year, and provenance is given only for sources with rows (#1302).
- `suggest_datasets` names the sources that can't answer grouped by reason, not one row each, and for help planning
  a study puts the calls to run, in order, ahead of its table (#1302).
- The hosted server no longer builds an answer whose rows are too large for it to hold (over 256 MiB before
  paging): it says so and how to narrow the question. No answer is cut.
- Kindergarten vaccination answers no longer word what CDC states for the 2023-24 school year as true of other years.
- Adult COVID-19 and RSV vaccination answers no longer call CDC's interval half width percentage points: CDC states no unit for
  it, so no interval is computed (#555).
- A kindergarten percent shows CDC's footnote symbols in its flag, so an exemption CDC marks "<" (fewer than 0.1%) is
  not read as an estimate.
- Adult COVID-19 and RSV vaccination intent is described as one week's survey answers, not as season-to-date.
- A new disease area, neglected tropical diseases (WHO's list), holds leprosy and rabies.

### Fixed

- A power, index or fraction written as a formula is no longer run into one number (10^5 could read 105).
- Comparing a publisher's own rates, percents or estimates: where a place and year has more than one figure under a
  breakdown, `compare_rates` now compares each set on its own rows (it returned no figures). Two sides that carry
  different breakdown values are named by them, and the answer says they differ (#548).
- Detroit dashboard answers now carry what the dashboards' own footnotes say. For the city's yearly TB, chlamydia,
  hepatitis C and syphilis figures: case counts include confirmed and probable cases, the population behind each rate
  is named, and congenital syphilis is per 100,000 live births. The "late syphilis" series is now "latent syphilis
  (unknown duration or late)". Notes are also added for Detroit's measles, hospital, COVID-19, vaccination and HIV
  care figures.
- A misnamed tool or argument is answered at once by the hosted server, even while another question is running.
- ILINet's New York City rows are matched to New York City, not left without a place (#1151).
- A question about medical exemptions among kindergartners gives CDC's medical exemption figure. It used to give the
  non-medical figure alone.
- County measles cases read again, for 2025 and 2026, with the cases MDHHS counts as part of an outbreak.
- A newly added source that can't be downloaded no longer holds back the weekly data release. It is left out
  and added by the next refresh that downloads it.
- A warning-level data check with no values to check no longer holds back the weekly data release.
- A year's flag meaning and place note now come from the same week as the figure; an unflagged week no longer shows
  an earlier week's meaning.
- A weekly release that matches one already published is no longer published again as a correction.
- NNDSS tables for week 12 of 2023 no longer give areas the wrong kind of place. CDC printed that week's areas in
  alphabetical order, so Guam and Puerto Rico were called states, Utah, Vermont, Virginia and Washington were called
  territories, and comparing that week's tables said 16 areas were "not keyed". Each area is now read under the
  heading it has in every other week.
- A wording-only change to a source's contract no longer makes the server leave out its private copy of the
  publisher's tables, so figures such as Michigan's HIV and STI trends are shown from it again.
- When such a copy can't be used, the answer says why and points to the publisher's page, instead of saying that
  reading data is turned off.
- WHO notes now say what WHO's own reports say: the hepatitis low-to-high ranges are not 95% confidence
  intervals, malaria deaths for near-elimination countries are the registered deaths without adjustment, and
  India's tuberculosis and malaria estimates are missing because WHO has them under review.
- Notes that a CDC, CMS, HHS or Michigan publisher "doesn't say" something now say what its own pages say. Among
  them: ABCs case and death counts are CDC's national estimates while its rates are for the surveillance areas,
  group B streptococcus infant rates are per 1,000 live births, and Michigan vaccination coverage is by residence.
- `query_sql`'s limit on how large a value can grow now also counts long quoted text in the query and grouped
  values such as `(state, year)`, and a `strftime` date format is limited to 100 characters.
- Asking for "enteric adenovirus infection" now gives the same figures as "enteric adenovirus". It used to say no
  row matched, although CDC publishes them. If a source ever prints one condition under two spellings for the same
  place and week or year, each figure is shown on its own row and the two are never added together.
- The hosted server again answers from the saved tables of sources that are otherwise read live: they are now built
  with the code of the release it runs, and built again after each new release.
- The README now lists Michigan and Detroit health departments as covered.
- Asking which sources can answer a question stays short enough for a client to read as sources are added: a source
  marked "no" is listed without its citation, which `describe_dataset` gives.
- CDC's flu data (ILINet) and weekly NNDSS tables can be asked about the U.S. Virgin Islands or the Northern Mariana
  Islands by any of their official names. ILINet, for example, prints only `Virgin Islands` (#1151). A few other
  sources print `Virgin Islands` or `VI` without saying which islands, and there the printed name is still needed.
- The weekly release is no longer held for every source when one source's file has a condition name that isn't
  listed for it, or prints a listed name in a spelling the registry shows differently.

## [0.1.8] - 2026-12-25

Answers now keep to facts about the data. This version also gives a group's own rate, finds everyday disease names,
says when a year you asked about is missing, and says more about what a comparison or trend can support.

**If you used 0.1.7 for any of these, check the figures again:**

- A question by a short or everyday name ("HIV infection", "CRE", "P&S syphilis", "Shiga toxin-producing
  Escherichia coli"): "HIV infection" missed some figures, new diagnoses included.
- A rate, comparison, trend, age adjustment or unusual-week check: it did not say what the data checks had found.
- A range of years: a year with no figure for your place was skipped without a word.
- A crude or age-adjusted rate from a very large count: the lower end of its 95% interval was too high (by 0.3 cases
  at 250,000, by 990 at 10 million).
- A provisional or part-year figure set beside GBD's: it was offered as a possible counterpart.
- Case reports of infections of heart-assist devices, septal occluders, vascular stents, dialysis shunts or vena cava
  filters: they were largely missing, so search again.

### Changed

What an answer says:

- **Notes are about the data:** suppressed, provisional and flagged values, coverage gaps, case-definition changes and
  publishers' warnings.
- **What the data checks found** is said as a plain fact about the publisher's data, only where it bears on the figure
  you asked for. `describe_dataset` lists everything found.
- **Everyday names** ("C. diff", "CLABSI", "West Nile", "ILI") come with a note on what the figure counts. For CMS
  hospital infection ratios, MRSA and C. difficile count hospital-onset, laboratory-identified events only.
- **Comparisons and trends** say when a case definition or a counted group changed (including TB by race and
  ethnicity at 2003), when a sum is only a minimum because values are suppressed, and when two tables print one total.
- A footnote-marked year, such as CDC's "2024*", is shown as printed, and the mark is explained.
- A question about a state to a source that reports by HHS region says which region holds it and what to ask next.
  A variant name on its own ("XFG", "JN.1") is read as that variant.
- RESP-NET answers say when influenza's season starts and ends, and that figures by group exist only for all sites
  combined.
- Whole counts print as whole numbers (420, not 420.0).

Finding prior work:

- `find_prior_work` also searches other names for organisms and procedures (transplants, LVAD and RVAD, mycotic
  aneurysm, nontuberculous mycobacteria, TAVR and TAVI), says which names it searched, links the same search on PubMed, and answers much faster.
- CROI abstracts are searchable while a year is still being read; the answer says how much of the year it covers. A
  year no longer waits for abstract pages the conference's site has removed; the answer says how many are missing.
- For meetings that cover more than infection, it says only the abstracts read as about infection were searched.

Speed:

- Sources that were read from the publisher for every question are now answered from a saved private copy where
  there is one. The answer says when the figures were read and what period they run through.
- Moving between counties of a source read page by page reads only the pages not already held.

### Added

- **Rates by group.** `get_rate` takes sex, age group and race or ethnicity, and `compare_rates` compares two groups,
  wherever the publisher gives the group's own rate, percent or estimate. No rate is worked out from a group's count.
- `describe_dataset` says how to read a source's figures, what not to do with them and which questions they answer,
  for Detroit's and Michigan's dashboards, many CDC and NCHS tables, the conference abstracts and Census populations.
- **More case reports.** Published case reports now also cover infections in organ and stem cell transplant
  patients, in pregnancy, after travel and in immunosuppressed patients (HIV included). Until each year has been read
  again, answers say it is only partly covered.
- A list of conference abstracts says how to check whether one became a paper, and the setup guide covers the
  optional OpenAlex connector.
- Answers say when CDC counts more rows than were loaded, when a source has far fewer rows than in the last release,
  and when two rows share the details that should identify one.
- STI and HIV state tables say whether a row is the nation, a state or a territory.
- New data product tables: hepatitis deaths, kindergarten vaccination coverage and exemptions, and CDC's ABCs
  pneumococcal, *Haemophilus influenzae* and meningococcal surveillance.

### Fixed

- **Missing years are said.** For example: "CDC's file has no figure for Michigan for 2022."
- **Exact 95% intervals** are right at any count, and a percent change's interval is worked out from unrounded
  bounds.
- **GBD comparisons.** A provisional or part-year figure is no longer shown as a possible counterpart of GBD's figure
  for the year; the row says why.
- **Vaccine questions** find coverage figures: "Tdap coverage among adolescents" lists the right source first, a
  vaccine's name alone says which coverage figures there are, and "up to date" is read as one phrase.
- **British and American spellings and plurals** (hospitalisation, gonorrhoea, vaccine) find the same sources.
- The list of sources names every place level you can ask for (region, city and WHO region were missing), and source
  descriptions no longer point to the registry's internal field names.
- **Everyday names find the same figures** as the publisher's own name for the condition.
- **Michigan's weekly COVID-19 and influenza immunization coverage** is answered again.
- **Conference abstracts** from IDWeek, SHEA, APIC, ICID and five other meetings keep superscripts (10^5, not "10 5")
  and symbols such as "<" once each year is next read from the publisher's records; until then, check such numbers at
  the abstract's link. Where a copy loses raised and lowered characters, the answer says so and names the abstracts.
  Stored CROI abstracts are read again from their saved pages (10^5, not 105).
- **Abstracts already held** are no longer lost when a publisher's records list fewer of a meeting's abstracts.
- **PubMed case reports** now take in infections of heart-assist devices, septal occluders, vascular stents, dialysis
  shunts and vena cava filters.
- A source read page by page from a slow publisher now declines at the start, with a plain reason, instead of running
  out of time part way.
- A source read live that this server's copy doesn't match says so plainly and gives the publisher's page.
- AHEAD's HIV figures and CDC's annual STI tables are no longer read with the last rows missing if a file is cut short.
- Detroit's measles vaccination is described as a percent, and COVID-19 vaccination by place as a share of 1.
- Accented letters and dashes survive on publishers' older pages.
- The hepatitis cases table no longer says it has HHS region rows, and the guides no longer say that data failing a
  check is withheld: it is used, with a note.

## [0.1.7] - 2026-12-25

This version fixes answers that gave one place's or one infection's figures for another. It adds 21 World Health
Organization measures, five more conferences and published case reports from PubMed, and makes answers plainer.

**If you used 0.1.6 for any of these, check the figures again:** group A strep, hepatitis A, SARS-CoV-2 variants in
Delaware, or a county whose source publishes only the state's figure.

### Fixed

Figures given for the wrong place or infection:

- **Counties and their state.** A statewide figure given for a county you asked about now says it is the state's. For
  example, Michigan's RSV vaccine coverage asked for Washtenaw County used to come back without saying so.
- **Delaware.** A question about SARS-CoV-2 variants in Delaware no longer returns the figures of HHS Region 10 (Alaska,
  Idaho, Oregon and Washington), which CDC labels "10".
- **U.S. territories.** "U.S. Virgin Islands" is no longer read as the United States.
- **Group A strep and hepatitis A.** A question about group A Streptococcus no longer also returns group B's figures,
  and one about hepatitis A, or "hepatitis A virus", no longer also returns figures for hepatitis B or C.
- An MDHHS page of county STI figures that names another county than the one asked for is no longer used.

Figures that were there but not found:

- **The United States.** A question that names the United States now reads the national figure of CDC's STI and
  tuberculosis tables, NHANES, CDC's respiratory virus test results (NREVSS), NCHS's respiratory deaths, CMS's
  hospital infection ratios and CDC's ILINet.
- **Counties and cities a source does hold.** An answer no longer says that a source reports only by state when its
  table has rows for the county or city you named. It names those rows and says how to read them.
- A county asked without its state, or with "MI", is now found in sources read live. A county written with its state
  now gets that state's wastewater samples for H5 and mpox, and the answer says they aren't for the county alone.
- A question for "TB" finds Detroit's tuberculosis figures, "EEE" and "LAC" are recognised, and "fluconazole
  resistance in C. auris" finds CDC's resistance figures.
- Two groups can be compared in a year the publisher marks provisional, such as CDC's 2024 STI figures.
- A question about congenital syphilis finds its rate per 100,000 live births and its cases, and is no longer offered a
  rate per 100,000 population that CDC doesn't publish. One about kindergarten vaccine exemptions finds the exemption
  figures.
- A label that CDC prints with hidden characters, such as "Non-U.S. Residents", is found when you type it normally.
- ICID's 2020 and 2024 meetings can now be searched in full. Each was held to a single abstract before.

What an answer says about its figures:

- Where the publisher printed a code instead of a number, such as "NR", the answer now shows the code, with its meaning
  where the publisher gives one, instead of saying the cell was empty. A rate that CDC AtlasPlus withheld now comes with
  CDC's reason.
- A figure for a year that hadn't ended when the data was fetched is marked as a part year when you read it over time.
- Detroit's immunization coverage is described as a percent, not a fraction.
- An age-adjusted question no longer says that CDC's own age-adjusted rate is shown when there is none. Three
  age-adjusted RESP-NET series that never held a figure are gone.
- A trend for FoodNet's sites no longer says there are no yearly counts.
- Asking about a condition such as legionella no longer shows only another condition's figures under what a source
  holds.
- A rate published once for a whole surveillance area says what area it covers.
- A suggested call to the IHME GBD connector says when it is for 2023 rather than the year you asked about.
- A question about a place no source covers says so, instead of an empty table that could be read as no cases.
- A wastewater question for a county says how to find the sites that serve it, instead of listing site numbers. A lone
  sample now says its site, its units and whether the target was detected.
- Comparing how a year was printed twice no longer suggests a week that the later tables haven't reached.
- *Haemophilus influenzae* rates by age, race and sex come only from CDC's rows per 100,000 people.
- Text in a number column, such as "nan", is left empty and reported with the answer, never read as a number.

The online server and installing:

- When something fails before the online server can answer, it says what to do in plain words.
- When the online server is busy, it says so while you are still waiting, instead of answering too late.
- A question in progress when the online server restarts is given time to finish, instead of coming back empty.
- After a restart, if the newest data needs a newer server, the online server uses the latest earlier data that covers
  the same sources, where there is any. Until it is updated, any figure can come from that earlier data.
- Installing on macOS 13 or 14 works again without extra build tools.

### Added

- **21 World Health Organization measures,** by country and year, read from WHO when you ask and never stored:
  - malaria: estimated incidence and deaths;
  - measles: reported cases, and first- and second-dose vaccine coverage;
  - hepatitis: new chronic hepatitis B and new hepatitis C infections, deaths from the two combined, hepatitis B surface
    antigen in children under 5, and hepatitis B vaccine coverage;
  - tuberculosis: deaths among HIV-negative people and treatment coverage; and for rifampicin-resistant tuberculosis,
    estimated cases, testing and treatment success;
  - HIV: antiretroviral therapy coverage;
  - DTP3 vaccine coverage;
  - drug resistance: gonorrhoea, with the number of isolates tested; *E. coli* bloodstream infections resistant to
    third-generation cephalosporins; and *Staphylococcus aureus* bloodstream infections that are MRSA.

  WHO gives no United States figure for malaria, new hepatitis B or C infections, hepatitis B and C deaths,
  antiretroviral coverage, or resistance in *E. coli* and *Staphylococcus aureus*.
- **Published case reports from PubMed:** 18,508 reports of infections of the heart, heart valves and large vessels,
  beside the conference abstracts. Each result says which of the two it is, and a retracted report always says it was
  retracted.
- **Abstracts from five more conferences:** the St. Jude/PIDS Pediatric Infectious Diseases Conference (2020 to 2026),
  the International Pediatric Antimicrobial Stewardship Conference (2024 to 2026), the STI & HIV World Congress (2011,
  2013 and 2015), the BASHH annual conference (2012 and 2015 to 2017) and the HIV Glasgow congress (2010, 2012 and
  2014).
- **Race and ethnicity rows** for CDC's ABCs (group A and group B strep, meningococcal, pneumococcal and *Haemophilus
  influenzae* disease), invasive *Staphylococcus aureus*, the percent of deaths involving COVID-19, influenza or RSV,
  and adult, RSV, COVID-19 and flu vaccination coverage. Each group keeps the publisher's own label. CDC doesn't say
  whether the ABCs or *Staphylococcus aureus* race groups count Hispanic patients, and the answer tells you so.
- **What not to do with a source's figures.** Describing a source now shows how to use it, what not to conclude from it,
  and questions it can answer, for the sources that have this so far. A few warnings also come with the figures: a
  legionellosis count, for example, says that it includes Pontiac fever.
- **Outpatient antibiotic prescriptions** per 1,000 people by state and year, from CDC, to set beside an infection
  figure for the same place. It is read from CDC when you ask and never republished.

### Changed

- **Plain column headings.** Tables now say "Rate per 100,000" or "95% interval, lower" instead of short field names.
- **Faster first answers.** After a quiet spell, a question about a condition's figures over time waits less on the
  online server, which now reads the private copies it needs at the same time. A search of abstracts and case reports
  still reads them one after another.
- **Searching case reports and abstracts.** A condition of several words is also found when a record holds all the words
  apart or in another order. Records with the words as you wrote them come first, and the answer says which is which.
- A question about the literature now gives you the search to run here and a short one for PubMed.
- Counts are shown as whole numbers, without ".0".
- The list of what the data can't tell you now comes in pages when it is long, so your app no longer cuts it off.
- Asking which sources can answer a question gives a shorter list: every source is still named, with less detail for
  those that don't cover the condition.
- When a conference's private copy holds nothing yet, as CROI's may, the answer says it is empty, not that it can't be
  reached.
- An answer now says so if NCHS's "provisional" column ever holds something other than that mark.
- Version 0.1.7 can't read six sources in an older data release: CDC's five ABCs sources and NCHS's percent of deaths
  involving COVID-19, influenza or RSV. If you run your own copy, update it when you move to the new data.

### Security

- A damaged or oversized PDF or web page from a publisher is refused in plain words, so it can't take the server down.

## [0.1.6] - 2026-12-24

### Added

- In a data release, or a copy you refresh yourself, an answer now says when the publisher sent records that couldn't
  be read (in a CSV file or a data portal feed) and so aren't in the figures. Sources read live from the publisher, or
  from the registry's private copies, don't say this yet.
- If you refresh your own copy over an earlier one, an answer now says when the new copy has less than half the rows
  of the earlier one, or when the publisher has started sending fields the registry doesn't read yet. The online
  server and data releases don't say this.

### Changed

- A stored copy or data release with a data check that ran and failed is no longer held back: you get the figures
  with the failure described beside them, as you already did for sources read live. A stored copy is still held back
  when a check could not run or had nothing to check, or when it has no rows. A data release is also held back when a
  check on the registry's own processing fails.
- A value the registry can't use no longer keeps a whole source out. The row stays with that cell empty, and the
  answer says how many rows are affected.
- If a copy being saved ever reads as one row per person, it is now saved and flagged rather than discarded. It is
  never shown or published, and the copy before it, if there is one, stays. A live read like that is still refused.
- Version 0.1.6 needs a data release built for it. It can't read nearly any public source in an older data release,
  and older versions can't read the new one. If you run your own copy, update it when you move to the new data.

## [0.1.5] - 2026-12-23

### Added

- New source, draft (contract not yet reviewed): `cdc_nssp_ed_demographics`, CDC's National Syndromic Surveillance
  Program's weekly percent of US emergency department visits for COVID-19, influenza, RSV and the three combined, by
  age group, sex and race and ethnicity. `get_series` answers for one age group, sex or group under CDC's own labels
  (ask for emergency department visits, or name the source).
- New sources, draft: `cdc_nwss_measles`, `cdc_nwss_h5` and `cdc_nwss_mpox`, CDC's wastewater sample results for
  measles, avian influenza A(H5) and mpox by sampling site. Some results come from WastewaterSCAN under
  non-commercial terms, so these are read live from CDC and never published. They are too large to read whole, so
  each question reads only the states it names (and its years); a question naming no state is told to name one.
- New sources, draft: `cdc_covidnet_clinical` and `cdc_rsvnet_clinical`, the underlying conditions, likely reason for
  admission and demographic make-up of COVID-19 and RSV hospitalizations in COVID-NET and RSV-NET. Their monthly rates
  per 100,000 are loaded too, but no `get_series` answer reads them yet: `query_sql` does. The weekly and cumulative
  rates and outcome percents already in `cdc_respnet` are not loaded a second time.
- New source, draft: `cdc_nvsn_positivity`, CDC's New Vaccine Surveillance Network's weekly percent of enrolled
  children with acute respiratory illness positive for RSV, influenza, SARS-CoV-2 and six other viruses, by age group,
  since 2017. CDC's 12-month table of the same network repeats these all-ages percents and is not loaded.
- New source, draft: `cdc_nhsn_nursing_home_resp`, weekly COVID-19, influenza and RSV infections, hospitalizations
  and vaccination among nursing home residents from CDC's National Healthcare Safety Network, by state and nation.
- New source, draft: `cdc_nhsn_admission_levels`, weekly COVID-19, influenza and RSV hospital admission rates per
  100,000 with CDC's admission level (Very Low to Very High), as first reported and never revised. Plain admission
  questions still go to the revised figures in `cdc_nhsn_hrd`.
- Detroit Health Department dashboards a clinician can ask about, each read live with its source: respiratory
  emergency visits by age and by race and ethnicity, respiratory immunization coverage and doses, measles cases
  and MMR coverage, COVID-19 cases by ZIP code, COVID-19 vaccination by place, age and sex, hospital bed
  occupancy, and the HIV Ending the Epidemic and Ryan White figures. Dates the dashboard shows without a year
  are left as open questions. The measles MMR-by-ZIP map is not read, because its worksheet is not a
  population count.
- Michigan Department of Health and Human Services dashboards a clinician can ask about, each read live
  with its source: respiratory immunization coverage and doses statewide, by age and on the county
  maps; older-adult RSV vaccine and infant RSV antibody coverage; and respiratory emergency-visit shares and admissions. Dates the dashboard
  shows without a year stay open questions. A marked figure is stored empty, with its mark shown.
- Michigan's HIV mortality dashboard, read live: yearly all-cause deaths among persons with HIV with the chart's figure for each category, mortality by sex, and the
  leading causes of death, as the front-page charts show them. The dashboard does not state what some of the rates
  are per, so that stays an open question.
- Five Detroit Health Department dashboards and Michigan's measles dashboard can now be kept as dated private
  copies, never published: the Detroit ones are read once a week. Weeks a dashboard has since dropped stay, and an
  answer says when a figure was revised between reads.
- Detroit's daily COVID-19 cases and deaths can be asked for by week ("weekly COVID-19 cases in Detroit"). Each
  week says how many of its days have no number; those are never counted as 0. A year of weekly figures is its MMWR year.
- Michigan measles cases by county can be asked for by the date the dashboard was read, with "Wayne County,
  Michigan" or "Wayne". The measles dashboard isn't answering at present, so it isn't read on a schedule and its figures may not be available here. A change
  between two read dates is not a count of cases by date of illness.

### Changed

- IDWeek, SHEA, APIC and ICID abstract text is now kept whenever an open bibliographic service returns it, whatever
  its licence. Each row still records the licence. APIC's abstracts have no text from those services, so they stay
  title and link.
- `get_trend` and `check_signal` never pick or combine figures that share a period (groups, sampling sites, units,
  clinical items): each series is fitted or checked on its own row and named, and where nothing tells two figures
  apart it says so instead. `get_rate` names each series too.
- A weekly trend is fitted over the latest 8 weeks, not the latest 8 rows.
- A long question takes no longer as sources are added: the breakdown words are read from it once.
- A CROI page the registry can't read in full no longer holds back its whole meeting year. The abstract is listed
  with what could be read (a title, number or text may be blank), and the search says how many there are.
- Conference abstract search now gives each abstract's text with its authors, journal, licence and link, online
  as well as on your own computer. Cite what you use and put it in your own words.

### Fixed

- CROI abstracts from 2022 to 2024 can be indexed. Those years print the title without the abstract's number, which
  had stopped each year at its first page.
- Conference abstract search (IDWeek, SHEA, APIC, ICID) works on the online server again, both from the prior
  work search and from a direct query.
- Michigan county syphilis, gonorrhea and chlamydia figures answer on the online server again, instead of
  saying the question needed too much memory.
- Michigan STI questions answer much faster on the online server.
- Paging through a long answer on the online server keeps working after the server restarts.

## [0.1.4] - 2026-12-23

### Security

- The weekly drift check and sitemap snapshots run in Playwright's own container image, pinned by digest and
  matching the Playwright version `uv.lock` pins, instead of downloading Chromium unverified at run time (#348).
- The routing check and the sealed TEST eval install one pinned `age` release, checked against its sha256
  (`scripts/install_age.sh`), instead of whatever the Ubuntu archive has; the routing ranker's output folder is a
  16 MiB tmpfs, so code under test can't fill the runner's disk (#484).
- The hosted server's egress-proxy opt-in now names the proxy it vouches for:
  `HDR_PROXY_ENFORCES_ALLOWLIST=<host:port>`, the host and port `HDR_HTTPS_PROXY` names. A declaration for another
  proxy is void, and the old `HDR_PROXY_ENFORCES_ALLOWLIST=1` (or any value that isn't `host:port`) is read as not
  set, with a warning that names the expected form, so a stale opt-in never vouches for a new proxy. An operator
  behind a proxy sets the new value before upgrading (docs/dev/hosting.md).
- A hub release is now read at the exact commit its release tag names when the server resolves it, and every file
  comes from that commit. `get_provenance` records the commit beside the tag, so a moved tag can't change what an
  answer read (#6).
- The server now downloads a hub release's `build.json` and checks it: its fingerprint, its layout, and that its
  build id matches what it says the build read. A damaged or mismatched file is refused in plain words instead of
  being named in provenance (#365).
- The hosted server's query child now limits its data segment (`RLIMIT_DATA`) to the same bound as its address
  space, reports its own memory use back to the server, and the server warns, and its health page says so, when it
  runs as root, where read-only cache files don't protect the data.

### Added

- New source, draft (contract not yet reviewed): `cdc_atlasplus_sti`, CDC's NCHHSTP AtlasPlus STI data: reported
  chlamydia, gonorrhea and syphilis (primary and secondary, early non-primary non-secondary, unknown duration or
  late, and congenital) cases and CDC's own rates, 2000-2024, for the United States, every state, DC and five
  territories, by race/ethnicity, sex and age group and their crossings, read from AtlasPlus's data service in nine
  declared requests (ADR 0023). `get_series` answers by sex ("women"), race/ethnicity ("non-Hispanic Black",
  "Hispanic") and age group under CDC's own labels; every race group but Hispanic/Latino is non-Hispanic, as
  AtlasPlus's notes say. AtlasPlus's suppression code is kept on every row with its meaning. Congenital syphilis
  rates are per 100,000 live births. Mart `fct_cdc_atlasplus_sti`, generated from its model contract.
- Staging extension `codebook_decode`: decodes a publisher's integer codes by its own codebook records in the same
  load, matched on the code and its variable type. A code the codebook doesn't list keeps its code and a label that
  says so ("not in CDC's codebook of <date>: code <n>"), counted by a warning-level rule. The codebook's records
  stay in the raw layer; staging counts only the data rows it stages (`StagingStep.raw_rows_where`).
- New sources, draft (contracts not yet reviewed): `cdc_hiv_diagnoses_characteristics` and
  `cdc_hiv_prevalence_characteristics`. They hold HIV diagnoses and persons living with diagnosed HIV in the
  United States, 2020 to 2024, by sex, age group, race/ethnicity, transmission category and region. Each figure
  is a count with CDC's rate per 100,000, from Tables 1a and 12a of CDC's NHSS data release workbook.
  `get_series` answers a question about women, men, an age group or a race/ethnicity group (such as Hispanic/Latino or Black/African American) from CDC's own rows (`sex`, `age_group`, `race_ethnicity`), and
  five years give `get_trend` a trend to fit. CDC's categories, subtotals and Total are kept exactly as printed,
  and are never added together. Prevalence answers only a question about prevalence or people living with HIV.
  Each mart row carries CDC's caution on counts under 12 and CDC's note on 2020 (COVID-19).
- The `wide_to_long` staging step can put one part of each key in a column of its own (`key_part`): the year
  `2020` of the printed key `2020 (COVID-19 pandemic)a`, which is kept as printed beside it.
- A weekly crawl report: the share of scheduled sources pulled on time against a 99% target, the error budget over
  four weeks, and the reason each missed source gave. It is kept on one GitHub issue.
- A crawl that failed is tried again an hour later, then four hours after that, running only the jobs that failed. One
  publisher being down for a morning no longer costs the week's data release.
- Detroit's COVID-19 deaths by date of death, March 2020 to February 2026, from the Detroit Health Department's
  archived dashboard. The dashboard shows most days only as "<16", and answers say how many days had no number.
- Detroit's COVID-19 cases and deaths by age, sex, race and ethnicity, as totals for the whole pandemic, from the same
  dashboard.
- COVID-19 and influenza patients, admissions and beds for each Michigan hospital, week by week from August 2020 to
  February 2024 (for example Sinai-Grace Hospital). The figures are HHS's, read from Carnegie Mellon University's copy
  because HHS took its own file down, and every answer says so.
- MDHHS's HIV Trends Report tables: new HIV diagnoses in Michigan each year, with MDHHS's own rates, for the state,
  the Detroit metro area, the local health departments, metro areas and cities, and by sex, race, age and
  transmission category. The city of Detroit and the Detroit Health Department's wider area are separate places.
  The 2016-2025 edition answers by default; the 2015-2024 edition is a source of its own, never mixed with it.
- `find_unloaded_data` also lists Tableau, Power BI and ArcGIS dashboards found on the health pages the weekly
  scan opened, when the catalog does not already hold them. Finding a dashboard never loads it.
- PDF reports that print one measure to a line, with nothing drawn between the figures, can be read as tables: every
  figure, label, note and footnote is kept as printed.
- Where a publisher prints a note about a figure, such as its own trend, the answer shows it beside the figure.
- A respiratory viruses data product (`contracts/products/respiratory_viruses.odps.yaml`) with its first port,
  `respnet_hospitalization_rates`: CDC RESP-NET's hospitalization rates per 100,000 for COVID-19, influenza and RSV,
  a view of every rate row of `fct_cdc_respnet`. No tool reads it yet; it is built and tested in every dbt build.
- The hosted server answers from every source, including WHO, AHEAD, Michigan and Detroit. Until now it held those
  back until test questions had passed (ADR 0027). `HDR_SOURCES_OFF` switches a source off by name.
- WHO figures can be asked for by country name ("Kenya", "South Korea", "Türkiye"), not only by code, and answers
  show the name.
- A question about Detroit reads the Detroit Health Department's emergency department and COVID-19 figures.
- The WHO tuberculosis and HIV sources say which countries WHO leaves out (India has no tuberculosis row).
- WHO's HIV estimates can be asked for by sex.
- `get_series` answers with the nearest figures held when it has no exact match: another source, the state for a city
  or county, everyone for a group, another measure or other years. The answer's notes say what differs. When no source
  here publishes the figure, a note says it may be a research gap and where to check first.
- Where a source publishes shares of 1, answers say them as percents too, and changes in percentage points.
- MDHHS's Annual Review of STI Trends tables: chlamydia, gonorrhea, primary and secondary syphilis and latent
  syphilis diagnoses in Michigan each year, with MDHHS's own rates, by age, race and sex, and by local health
  department, and syphilis counts by exposure group. The 2016-2025 edition answers by default; the 2015-2024 edition
  is a source of its own, never mixed with it.
- Each data refresh also saves a private copy of the publisher's own notes about every source, and the weekly crawl
  report says which notes changed or couldn't be read.
- After each data release, the weekly crawl report says which public sources the online tool and the next release
  of the server can't read, and what fixes each.
- A weekly job re-reads saved health department documents, keeps each new edition beside the earlier ones, and
  records which catalogued sources need to be pulled again. Finding a file never adds it to an answer.

### Changed

- One publisher being down no longer holds back the week's data release: that source stays at its last good pull,
  dated as it was pulled. Any source can also be pulled on its own, at any time, and published.
- Raw publisher files are archived in the private lake after every refresh. A missing Hugging Face token now fails the
  refresh instead of passing with nothing published.
- On the hosted server, `choose_output_format` and `get_publication_outlook`, which need no data engine, run
  beside it under the same deadline and counters, so a slow one never holds up a data question. At most
  `HDR_ENGINE_FREE_CALLS` (default 2) run at once; one more is told the server is busy.
- When `get_rate` can't work out a rate for a place you asked about, such as a health department's area that Census
  doesn't count, it now names the publisher's own rate for it in a note. The rows and columns stay as they were.
- `get_series` groups the figures it offers by the words to ask with, so a source with many of them names every kind.
- MDHHS's HIV source answers a question about "HIV" with everyone's figures and names its transmission, risk and other
  group figures, instead of returning them all.
- The NNDSS data marts (`fct_cdc_nndss_weekly`, `fct_cdc_nndss_annual`, `fct_cdc_nndss_annual_tables`) and every
  product view built from them now carry a `counts_what` column that says `deaths` for CDC's mortality conditions
  and `cases` for every other condition (#1019). The descriptions of the NNDSS count columns, and of the two
  all-condition data product ports, name the mortality conditions whose counts are deaths, so `describe_dataset`
  says so too. No row is dropped and no number changes.
- `serve --http` on an address other machines can reach logs a warning at start when `HDR_SIGNING_KEY` is unset,
  since page pins then stop working after every restart.
- In a source that covers one state, a city or county is found with or without the state after it: "Flint",
  "Flint, MI" and "Flint, Michigan" are the same place.
- The dataset discovery settings and the sitemap list are read from a private dataset,
  not from the repository (the old discovery settings file there is unread and is removed next). A copy of the registry without access to it can't show the list of public data that isn't
  loaded yet, and says so.
- `query_sql` qualifies every way of combining rows, not only sums (#214, #298). A count (including a plain
  `count(*)`), `count_if`, a largest or smallest value, an average, a product or a rank across places that takes in
  the publisher's total rows (such as the national row beside the states) now says so in the method notes, with the
  same figure without the total rows in a column beside it (or the `WHERE` to leave them out for a rank). An
  average, largest or smallest value of a count with no number says it reads the reported values only, with how many
  had no number beside it, and an average or product of weekly counts across weeks says that each week's count can
  be low because late reports go into the year-to-date count. `count_if` and a sum of ones now give one answer on
  one table.
- `query_sql` now refuses `initcap()`, column names ending in `_without_total_rows`, `_values_with_no_number`, or
  `_suppressed_rows`, and two output columns with the same name when guard columns are added beside them.
- A `query_sql` answer that may read *C. auris* screening rows (any label the source's contract declares is not
  incidence) now carries that declaration's reason in its caveats, with the clinical cases' label to ask for
  beside it, so a rate worked out in SQL from screening detections says what it is (#217).
- When you ask for one place by sex, race or age, `suggest_datasets` now says a source can't split its figures that
  way even if a source for some other state could.
- `compare_rates` on a split that MDHHS's STI trends tables print only as joined groups (race by sex) now names the
  groups to ask for.
- Figures from a private PDF now show every note that goes with them, such as the counties a district health
  department serves.
- Each fact about a dataset is written in one file. `make contracts` now writes the hub product's output ports from
  the catalog and contracts, the topic products' input ports and versions, and each data product view's columns from
  its mart, and the private-store fill lists its sources from the catalog.

### Fixed

- A trend no longer reads part of a year as a whole year. HIV diagnoses in Michigan for 2018-2026 looked like a fall
  of 3.8% a year because 2026 ran only through June; the trend now stops at 2025 (0.2% a year) and shows the 2026
  count so far beside it. This holds for every source: a year that had not ended when its figures were fetched, or
  that the publisher says stops part way, is never fitted, whatever `include_provisional` says (#594).
- Asking for an age group a vaccination coverage source doesn't hold no longer says the rows "are for everyone". The
  answer names the groups it does hold (for RSV: '75+ years' and '50-74 years (high risk)'), and each semantic model
  says which of its series is one group's own figure (a breakdown with `own_groups`) (#289).
- An age written into the condition ("RSV vaccination adults 65 and older") now gets a next step that works: ask for
  the vaccination with that age group.
- "Td or Tdap vaccination" and "Zoster (Shingles) vaccination" reach their coverage series.
- The questions that change how a number reads are quoted beside it: the jump in the CRE case rate from 2015 to 2016,
  the single Pennsylvania and Oregon rows for Lyme disease in 1992 and 1993, the Lyme case definitions, and the
  unconfirmed scale of RSV coverage, which is no longer restated as fact.
- A trend with too few points says what to do next.
- A publisher's statement that its whole table is provisional or may be revised is now on every row of FluView
  ILINet, RESP-NET (running totals included), the two NCHS COVID-19 death tables, the HHS hospital capacity file, NSSP
  laboratory positivity and NORS outbreaks (#191). These sources need a re-pull and a release that passes the gate
  before a server with these contracts reads them.
- Child (24 months) and teen (13-17) coverage are declared as one age's figures, so no other age group is answered
  as them.
- Rows a publisher says it may revise are flagged so by the rate tools.
- How places are assigned no longer tells a physician to "see openQuestions".
- Where a publisher advises against comparing places, comparing years or reading a trend with its figures, or urges
  care, `get_rate`, `compare_rates`, `get_trend`, `age_adjust` and `check_signal` now say so in one plain sentence
  with the publisher's own words, and still give the figure. Among others, this covers CDC's West Nile and other
  ArboNET counts, HIV figures for 2020 and preliminary years, flu-like illness, and Lyme disease from 2022 in
  its county table and the finalized annual tables. Where the
  publisher discourages putting certain years in a trend, the same trend without them is shown beside the first (#623).
- A PDF or other file that the browser starts as a download is kept as the fetch result, so a source marked
  `browser: true` can read it.
- A large page, such as a health department's sitemap, is no longer saved empty because the browser closed too soon.
- `get_series` said no source reports "childhood vaccination", though CDC's survey of young children is loaded. A
  question about vaccination that names no vaccine now gets every coverage series of the ages it names, and
  "childhood MMR" is read as a question about the vaccine. A question naming a vaccine and an age group a series
  doesn't cover still gets the figure, with a note of the ages it is of (#204).
- Issues that the project's own workflows open (refresh, drift, sitemap, discovery, fuzzing, routing, branch
  hygiene, mutation survivors, live checks and CI time) now carry a type, an area and a priority label, or
  `needs-triage`, so they reach the triage queue (#343).
- A failed release opens, or comments on, one "Release failed" issue, and a failed Space deploy one "Space deploy
  failed" issue, instead of showing only on the Actions tab (#530).
- A failed CI run on a push to main, or the nightly run, opens or comments on one "main is red" issue naming the run
  and its failed jobs. It is not a check: nothing waits for it (#998).
- The weekly refresh keeps a blocked load's lake, so its raw bytes reach the private raw archive for inspection;
  a blocked source is still never published (#152).
- The CROI crawl ends before it crawls when run from any branch but main, so a branch run can't cut CROI's 120 s
  crawl delay short for the next main run (#941).
- `suggest_datasets` no longer leads a plain question about a disease (polio, varicella, hepatitis A or B) with a
  vaccination coverage source named after the vaccine. Coverage still answers a question that asks about
  vaccination.
- The CROI crawl accepts abstract pages whose address carries no year. One such page used to stop its whole year.
- A yearly count added up from days with no number said so only when a rate could be worked out. It now always does.
- An answer about deaths no longer says a source counts no cases when it does.
- The nightly live checks wait before their one retry of a failed check, so a publisher's rate limit can reset
  first. The wait is read from `control_plane/live_checks.yaml` (`retry_wait_s`); without it the job runs
  no check and says which setting is missing.
- The nightly live checks' public tracking issue no longer quotes failure messages for sources whose licence
  forbids publishing their data, such as WHO's: it captures child pytest output so restricted values never reach the public job log, and names the check with a note that its details are not quoted.
- `make changelog` now points the `[Unreleased]` link at the changes since the version it just released.
- CDC NNDSS's pediatric influenza, pediatric COVID-19 and varicella mortality figures are now served as deaths, not
  cases (#471). `get_series` with measure "deaths" finds them, and `suggest_datasets` can offer NNDSS for a question
  about these deaths. Pediatric deaths are of children under 18 (CDC's case definitions), so a rate from them divides
  by the population of those ages where one is loaded, and says so when it can't; no all-ages GBD call is suggested
  beside them. A question about everyone's influenza or COVID-19 deaths still says NNDSS doesn't hold them. No
  published number changes.
- Figures arrived with nothing saying that something about them isn't yet confirmed. A source's open questions
  with its publisher (how a flag reads, what a jump between years means, which case definition a year uses)
  reached only describe_dataset and list_caveats. Every answer that returns figures from such a source now says
  how many questions about how its figures read are not yet confirmed, and that describe_dataset sets out each
  one: get_series, get_aligned_with_gbd, query_sql, the rate, comparison, trend, age-adjustment and signal tools,
  and the published-figure answers. The published-figure answers also carry every general caveat of the source,
  where before they kept only the first three (#289).
- An open question can now carry its own wording for a physician (`plain`), which answers quote, and the
  conditions whose figures it may change (`affects: {conditions: [...]}`), so it travels only with answers about
  them (#1063). Questions without a physician's wording are counted, never quoted.
- `query_sql` pages of a UNION, INTERSECT or EXCEPT over `SELECT *` now come in one fixed order, so a later page
  no longer asks you to start again from page 1 because tied rows came back in a different order.
- The hosted server answers "busy, try again in a minute" when too many slow hub downloads are still running after
  their questions timed out, instead of starting yet another one.
- Provisional rows said they had no status. NCHS marks every 2025-26 row of its weekly percent of deaths
  '(provisional)' and the contract names that column, but every answer row said "the publisher marks no
  provisional or final status". Each row now carries the publisher's own mark, read from the contract's
  `idDimensions.provisionalFlag` (for any dataset, not only NCHS), and a row without it says it is unmarked, never
  final. A total over several rows says how many of them are marked. A publisher's statement for a whole table is
  now declared as `idDimensions.datasetStatus` and quoted on every row (#191): NREVSS test positivity ("All data
  are provisional and subject to change."; contract 0.2.0, re-pull).
- The facts for NREVSS test positivity and NCHS's weekly percent of deaths now carry the same period status, and a
  row's part-year or footnote mark is read first, beside its status, never hidden by it.
- Detroit's respiratory dashboard was refused in any week with nothing suppressed.
- Detroit's yearly tuberculosis, syphilis, chlamydia and hepatitis C figures can be asked for as "Detroit"; until now
  the question found no rows.
- A county or city question suggests the GBD call for its state, the nearest place GBD has.
- An SQL answer says what each interval bound it reads is, such as the lower 95% bound of new infections.
- compare_rates compares one group (women, say) between two years or two places.
- The margin MDHHS prints beside each STI rate is shown, with a note that MDHHS doesn't say what it is.
- A change in Detroit's emergency visit shares, published as fractions, is no longer described as percentage points.
- Detroit's dashboards answer in about half the time, and a passing gateway error is tried again instead of failing.
- WHO doesn't say what level its HIV range is, so answers no longer call it a 95% interval as if WHO did.
- A WHO figure printed as "<0.01" is marked as a limit; until now it was shown as exactly 0.01.
- A question about one source is no longer refused because the Census population file couldn't be read.
- A comparison of two places or years uses the publisher's own rates when the counts give no ratio.
- `compare_rates` can set one week of a weekly series beside another (`week` and `other_week`).
- A dashboard that opens without its data is opened once more before the answer says it couldn't be read.
- Dashboards that send a large answer (Michigan's respiratory immunization dashboard sends about 30 MB) or answer
  slowly (Detroit's) are now read instead of looking empty, and a map with a mark that has no location is read with
  that mark's place left empty.
- The hub's data product file called Detroit's five dashboards and MDHHS's measles dashboard "private tier". They are
  read live and never stored, so they now read "Listed, not hosted" with the catalog's tier, `live`, as the other
  sources read live do. MDHHS's STI tables were still described as never stored; they are kept in a private store.
- The weekly refresh can rebuild a source's last good pull under a newer contract from the pull's own saved bytes,
  dated as it was pulled, so a publisher outage after a contract change no longer stops the release.

## [0.1.3] - 2026-12-22

Data releases publish again: checks that belong to sources read live or kept private no longer hold them back. The
server reads CDC's SARS-CoV-2 variant proportions as they are now labelled, `suggest_datasets` handles places and
"per 100,000" questions better, and every answer words its next step the same way. The page fetcher, the file
readers and the statistics refuse malformed input in plain words.

### Security

- `browser_fetch` now checks redirect chains on all subresource responses (not only documents and captured paths),
  names stray host(s) on `redirect_refused`, checks `Content-Length` before reading response bodies, and validates
  `HDR_HTTPS_PROXY` (preserving IPv6 brackets) through the same parser as `fetch`.
- `private.stored_rows` validates partition names against `_PARTITION`, `private.swap_in` restores an interrupted
  `.old` backup before downloading and preserves the existing cache if renaming fails, and `private.purge` also
  removes leftover `.old` and `.new` hub cache siblings.
- Trusted gate (`ratchet.py`): tighten four checks — flag removed or narrowed `pull_request` trigger filters
  (`paths`, `paths-ignore`, `branches`, `branches-ignore`, `types`) on required-check workflows (allowlistable from
  `main`), fingerprint pre-commit top-level (`exclude`, `files`, `default_stages`) and per-hook execution/scope keys
  (including `language`, `always_run`, `pass_filenames`, `repo`, `rev`), detect top-level assignment, `+=`, import,
  and star-import bindings for collection hooks and `pytest_plugins` in `conftest.py`, and include `_pytest.outcomes`
  `skip`/`xfail`/`importorskip` in `ImportFrom` alias resolution.

### Added

- A cognitive complexity gate (complexipy) in the commit hooks and CI's Checks job: a function a change adds may not
  score over 15, and an edited function over 15 may not score higher than at the merge base of the base branch.
  Functions the change leaves alone pass, so code already over the limit passes until it is touched. A moved file
  or a renamed function counts as new.
- The Trusted gate flags a new or changed collection hook in a `conftest.py` (`pytest_ignore_collect`,
  `pytest_collection_modifyitems` and the others that decide which tests run), as it does a test deselection; an
  entry allows one version of the hook (#1045).

### Changed

- Building a release re-checks that every raw file a snapshot cites still matches its sha256. It also records a
  digest of the tables the build wrote, for that build and dbt run, in the build's manifest. A later build of the
  same inputs that wrote other tables is held.
- Pull-request fuzzing (ClusterFuzzLite, about 25 minutes of runner time) now starts only when a change touches a
  module the fuzz harnesses can run, the harnesses or their builder, not for every change under `src/`. A test keeps
  the list equal to the harnesses' imports.
- CI's dbt build on the fixtures now runs in a job of its own ("dbt build"), beside Checks instead of inside it, and
  its two bad-fixture scenarios run side by side. Checks (the hooks and the Projects kit) no longer waits for dbt, and
  dbt no longer shares four cores with the hooks. "CI result" requires both.
- The research index's column roles (the abstract text with its tier and licence, the PubMed ids, the attribution
  fields and each enriching API's provenance columns) are declared in each conference's catalog entry
  (`research_columns`) and read by the harvester and the publish checks, no longer written in code. The registry
  checks at load that every column named is one the contract declares (#1066).
- CLAUDE.md and the developer docs match the gate audit (the maintainer's decision of 20 Dec 2026): an allowlist
  entry lands with the change that needs it, except one for a loosened required check or a removed hook; the
  Trusted gate's rule list drops the test-count, budget and mutation rules; release, Dependabot, allowlist-only and
  one-value control-plane config pull requests get `/code-review` only, plus one area review when they touch
  workflows, the ruleset, a main-only allowlist entry, or the fetch, SQL-sandbox or hosted-server code; CI runs everything on every run; branch hygiene has no
  `pre-pr/` rules.
- CLAUDE.md's "How changes land": one pull request per workstream, one commit per section, squash-merged; a
  workstream splits only where a hard rule or the Trusted gate's gate-file rule requires it.
- Every review finding is either fixed in the pull request or noted in it as a nit, and nothing else: no follow-up
  issues (CLAUDE.md and the fix-round skill).
- The npm release job checks PyPI for the new version every 10 seconds instead of every 30, so it publishes up to 20
  seconds sooner after PyPI has the release. It still gives up after 40 minutes.
- Answers now label the next step one way, "What to do next:", in notes as well as in declines, so one reply no
  longer says both "Next step:" and "What to do next:" (#954). A restricted source the hosted server doesn't read
  yet gives the publisher's own page once, under "What to do next:", instead of inside the message, including when
  a rate or trend answer leaves it out beside another source.
- The parts printed beside a table in plain text now come under plain headings instead of field names: "How to
  present these figures", "Outside this registry (ask another connector)", "IHME GBD connector call to run next",
  "Literature connectors to search", "Counts over the reporting areas" and "Review worksheet" (#954). When no
  source could be read, the reply no longer prints the decline's code. `fmt="json"` keeps every key and code
  as before.
- Pull-request fuzzing (ClusterFuzzLite) now runs 5 minutes, shared among the harnesses a change reaches, instead of
  20 (the maintainer's decision of 20 Dec 2026), and its job times out after 20 minutes instead of 45. The Thursday
  batch run, which fuzzes each harness for much longer, is unchanged.
- CI's test shards now split the suite by whole test files instead of single tests. Each shard collects only
  its own files, so a runner no longer spends its first minute collecting the tests the other nine run, and a test
  module's setup runs on one shard instead of all ten. Locally a shard with coverage went from about 129 s to about
  72 s. The weights in `tests/shard_weights.json` are now per file, and the coverage floor is unchanged.
- CI's offline tests run in 6 shards instead of 10 (the gate audit's G3, the maintainer's decision of 20 Dec 2026),
  balanced on test times measured afresh after the #1001 test speed-ups: four fewer runners per CI run.
- The Trusted gate is simpler (the gate audit, the maintainer's decision of 20 Dec 2026). It no longer counts tests,
  CI time budgets or mutation jobs. An allowlist entry lands with the change that needs it, and the gate's summary
  lists every entry a change adds. In `tests/`, a `noqa` or type-ignore that names its code passes. Skips are found
  in the code itself, so a string that mentions one is not a skip. The hook-bypass rule no longer reads prose. Its
  own files are now just `ratchet.py` and `trusted-gate.yml`, and tests may change with them.

### Removed

- CI time budgets: `ci/budgets.yml`, its "Budgets only tighten" step, its commit hook and its tests (the gate
  audit, the maintainer's decision of 20 Dec 2026). The nightly CI time run still flags a job that got slower,
  judged against main's own last 20 green runs, and fails no CI run.
- The merge-queue machinery: CI no longer narrows a pull request's run, so every run runs everything with the
  coverage floor; `scripts/merge_queue.py`, `scripts/ci_probe.py`, the CI probes and the `merge_group` triggers in
  CI and CodeQL are gone (main has no merge queue).
- The Python-version handshake between CI's jobs, constant since the project became 3.13-only.
- Branch hygiene's `pre-pr/` rules: no `pre-pr/` branches are left, so a closed pull request now only tags a merged
  head (closes #135).
- `tests/test_ci_concurrency.py`, which asserted workflow text, and the allowlist entries nothing matches any more.
- The Trusted gate's `merge_group` trigger (the gate audit's G7): main has no merge queue, and a queue would run the
  queued commit's copy of the workflow. The gate now runs on `pull_request_target` only.

### Fixed

- The weekly release is no longer held for the tests of the live-only and private-tier models, which a lake build
  leaves out. Any other test with no result still holds the release.
- A quality rule's value that contains the text `{object}` stays a value. Before, it was read as the table's name.
- SARS-CoV-2 variant proportions (CDC) no longer hold back the weekly data release. CDC labels 34 Nowcast rows
  with the variant NA and doesn't say what NA means. Those rows are now served under CDC's own label, with a
  caveat that CDC hasn't confirmed what the label means.
- SARS-CoV-2 variant proportions (CDC) list ST.1, the lineage CDC first published in its release of
  18 December 2026.
- `suggest_datasets`: a place the server can't look up no longer turns the whole answer into "unknown". The places
  it can read keep their answers. The place it can't read gets its own feasibility part, with the exact spelling
  to use for a county written without its state ("Wayne County, Michigan"). When two states are named, it shows
  both spellings and chooses neither. A county written with its state, with or without a comma ("Wayne County
  Michigan", "Wayne and Oakland counties, Michigan"), still asks about that state's county (#904).
- `suggest_datasets`: a rate question worded without "rate", such as "per 100,000" or "how common", now names the
  Census population as the denominator, and their words are never read as a condition. The phrasings are their own
  key in `semantic/_question_words.yaml`, so the sources that fit keep their order (#925).
- `suggest_datasets`: a rate asked per something other than people, such as "per 100,000 live births", is no longer
  offered a Census population as its denominator, and "live births" is no longer read as a condition. The bases come
  from the units the semantic models declare, and the words for people from `people_words` in
  `semantic/_question_words.yaml` (#1067).
- `adapters/xlsx` refuses negative shared-string indices; `adapters/tableau` validates both `paneIndices` and
  `columnIndices` and converts malformed UTF-8, chunk-length, segment, and index shapes into `TableauLayoutError`;
  `adapters/socrata` moves `max_pages` into `SocrataConfig` (default omitted from serialized config), raises
  `SocrataPageLimitError` (`too_many_pages`) when exceeded, and converts malformed JSON/metadata into
  `LayoutError`; `adapters/html` counts text nodes against `MAX_NODES` and memoizes descendant selector matching.
- Statistical helpers (`stats.py`) now refuse `NaN`/`Inf` inputs and guard against exponential overflow and
  weight/draw underflow with `StatsError` instead of raising unhandled `OverflowError`, `ValueError`, or
  `ZeroDivisionError`.

## [0.1.2] - 2026-12-20

One Python, 3.13, everywhere; `get_aligned_with_gbd` says how each row relates to GBD and no longer puts a GBD
lookup on a year GBD doesn't cover; `compare_publications` sets CDC's finalized annual count beside both weekly
printings; and `suggest_datasets` no longer offers counts for a percent-positive question. It is also the first
release whose npm package publishes through npm trusted publishing alone, with no stored token.

### Added

- The weekly dataset discovery job can retry a busy catalog page (429 or 503) instead of dropping that portal for
  the week (#946). It retries only when `control_plane/discovery.yaml` names both `catalog_api.max_retries` and
  `catalog_api.max_wait_seconds`, waits as the page's Retry-After asks (or 5 s doubling to at most 60 s when the
  page gives none), and never waits longer than the config allows or past the run's time limit
  (`screen.max_run_minutes`). `run.json` records how long the listings waited. Without the two keys nothing
  changes.
- The `compare_publications` review worksheet now says what is counted (reported cases, as counts, with no rate
  worked out), how final each printing is, and which areas only one table prints. For a whole year, it sets CDC's
  finalized annual count beside both weekly printings: the national row, and for how many areas the finalized
  annual count equals both printings, the later only, the first only, or neither. It is described, never chosen. With `fmt="json"`,
  `review_candidates` lists each area's change, ranks, a summary without it and its publisher rows, and
  `review_replay` gives the study-manifest step and sources for asking again in a new session. The prior-work
  hand-off says plainly when no conference abstract index can be searched (#909).

### Changed

- CI's offline tests now run in 10 shards instead of 2, balanced by each test's recorded time, aiming to bring a
  pull request's run from about 15 minutes to about 5. The 85% coverage floor still applies to every run.
- `get_aligned_with_gbd` says on each row how it relates to GBD (#902), in a plain one-sentence note
  (`gbd_relationship_note`). With `fmt="json"`, for client code only, two more columns give the same as codes:
  `gbd_relationship` (`comparable_candidate`, `context_only` or `unresolved`), `gbd_reasons`
  (reason codes separated by `;`, such as `year_outside_coverage`, `broader_pathogen_scope` or
  `measure_unsupported`). The CSV shows the note only. A row whose year is after GBD's last
  year, whose GBD cause or pathogen covers more or less than what was observed, or whose part of a place isn't the
  whole place, is `context_only` and carries no call; a GBD lookup worth reading as background is listed once in
  the new `gbd_context` section, never on a row. Every observed row is still returned.

  Migrating: read columns by name, not by position (`suggested_gbd_call` is still the last column). A client that
  joined rows to GBD on `suggested_gbd_call` alone should join only `comparable_candidate` rows, show
  `context_only` rows as background, and show GBD's figure for an `unresolved` row as unconfirmed, saying what is
  unknown. No GBD cause is yet declared to count the same infections as a condition (a contract's `gbdScope`
  with `scope: same`), so until a maintainer reviews those mappings no row is `comparable_candidate`: an empty join
  is expected, not a finding.
- The C. auris contracts (`cdc_nndss_weekly` 0.6.1, `cdc_nndss_annual_tables` 0.1.1, `cdc_arln_cauris` 0.1.1, patch bumps: `gbdScope` is metadata, #950)
  record, in a new `gbdScope` customProperty and in their limitations, that GBD's Candida spp. is a genus-level
  group broader than C. auris, which was reclassified in 2024 as *Candidozyma auris*, so a GBD Candida figure is
  never a C. auris figure. The sources are GBD 2023's meningitis study, GBD 2019's 85-pathogen study, Liu et al.
  2024 (Persoonia) and NCBI Taxonomy. `validate` fails if a `gbdScope` entry disagrees with the catalog's
  `gbd.causes`.
- A metadata-only contract change no longer needs an owner compatibility decision (the maintainer's decision of
  20 Dec 2026, ADR 0026). A hub release or lake snapshot built with the earlier text is read when every path that
  changed since is metadata. The server works this out when it loads, from the earlier text kept byte for byte in
  `contracts/_history`, and refuses anything else, including a change it can't classify. Rules, terms and schema
  changes still need a rebuilt release. `make contract-versions` asks for the earlier text instead of printing a
  `decide compatibility` command.
- NSSP emergency department percentages now say whether each is CDC's observed or smoothed figure, that it is a
  share of emergency department visits rather than a rate in the population, and that county rows carry their
  Health Service Area's figure.
- `compare_publications` now reads its weekly pairs from a generated dbt model,
  `int_cdc_nndss_weekly_publication_pairs` (`make contracts`). The model has one row per reporting area,
  condition, reference year and MMWR week: the year's running total in its own table beside the same year to
  the same week in the next year's table, each pair with a status. Dash, suppressed and unpaired rows are kept,
  and an empty cell is never a zero. The tool runs the model's own SQL, so the pairing is defined once, and its
  answers are unchanged. dbt tests check the statuses and one row per key, and dbt unit tests cover each status
  (#926).
- The project now uses one Python, 3.13 (the maintainer's decision of 20 Dec 2026). The package requires Python
  3.13 (`requires-python = ">=3.13,<3.14"`), every CI run and workflow tests or runs on 3.13 alone, and the npm
  launcher (`npx health-data-registry`) asks uv for 3.13. The hosted Space already ran 3.13. Before, pull requests
  tested on 3.12 while main tested on both. If you run the server with uv, it installs Python 3.13 when your
  computer doesn't have it.
- The Trusted gate runs on Python 3.13 too. It moved first, in a pull request of its own, so the gate could still
  install main's locked environment once the package required 3.13.

### Fixed

- `get_aligned_with_gbd` no longer puts a GBD 2023 lookup on a later year's row (a 2025 C. auris count was given a
  2023 Candida spp. call), no longer drops the measure from a pathogen lookup so the connector's default measure
  stood in for case counts, and asks a pathogen lookup for the row's own year.
- The Refine my hypothesis workflow, and the GBD rules in the data conventions, no longer read GBD's uncertainty
  range as a test of reported counts.
- `suggest_datasets` no longer offers counts as the answer to a percent-positive question ("screening positivity
  for C. auris in Michigan"). A source that holds case counts or screening detections but not how many people were
  tested now says so, and points to the counts it does hold. A source that publishes its own percent of tests
  positive still answers.
- The Trusted gate has failed to start on every pull request since 4 Dec 2026 (#421). From 2 Dec 2026, GitHub
  blocks `pull_request_target` by default in public repositories, and the gate runs on that event so that it uses
  main's copy of its own file. `docs/dev/README.md#the-trusted-gate` and the workflow's header now give the
  maintainer's fix: an active Actions event policy that targets `trusted-gate.yml` only and allows the events in
  its `on:` block. They also say how to check that the gate runs again once the workflow is turned back on, and
  that the policy's scope is right. The workflow itself is unchanged.

## [0.1.1] - 2026-12-20

New tools and answers since 0.1.0: `compare_publications`, `find_unloaded_data`, the access audit, CROI's
abstracts in `find_prior_work`, and plainer refusals. It is also the first release whose npm package can publish
through the release workflow from its own tag, including npm's first publish.

### Added

- The access audit (#908) now lists every resource whose publisher terms, institutional reading, application
  policy and actual storage disagree first, for the maintainer to settle; it settles none. With `--lake` it also
  reads the lake's snapshot manifests as automated attempts, beside the fetch log, and names any manifest it can't
  read instead of stopping.
- The access audit's first slice (#908), for maintainers only: a data dictionary and reviewer worksheet
  (`docs/dev/access-audit.md`) and an offline report, `health-data-registry access-audit`, that keeps policy
  exclusions, refusals, browser-only tables, parse failures, suppression, wrong places and successes apart. It
  fetches nothing and adds nothing to the MCP server. Each fetch-log error row now carries its refusal code.
- `compare_publications` now shows CDC's finalized annual figure (NNDSS annual Table 2) beside both weekly
  printings for a whole-year comparison, with the change from each where both are numbers, in numbers and in
  words, and the finalized table's own source and fetch time. A weekly figure that equals the finalized one is still
  a provisional weekly figure. Areas are matched only by place, by the declared part of a place, or by a reviewed
  link between the two tables' names; finalized rows left unmatched are named in the answer. For now this covers
  clinical C. auris in 2023, the one condition and year the registry holds (#903, #11).
- `compare_publications` (and the `compare-publications` command): did a year's figure change when the next year's
  table printed it again? For CDC's NNDSS weekly tables, one row per reporting area at one MMWR week, pairing year
  Y's own year-to-date with the Y+1 table's prior-year year-to-date. Each row has both figures, their flags, what
  each side holds, the difference for two numbers, each side's case status and the publisher's row keys. A
  `pairing_summary` counts the areas by pairing status, place kind and transition, and shows the national row
  separately. A week the later year doesn't have (week 53) is reported as unpaired, never matched to another week.
  Neither figure is called final, and no reason for a change is given (#903).
- An optional network check (`tests/integration/test_live_nndss_table2d_reconcile.py`, marker `network`) reconciles
  CDC's three printings of 2023 clinical *C. auris*: the 2023 and 2024 week-52 weekly tables and the finalized annual
  Table 2d. It reconciles them area by area, with the registry's own matching rules, and checks structure only,
  never that the printings agree. [docs/dev/publication-revisions.md](docs/dev/publication-revisions.md) is the QA
  procedure that compares `compare_publications`' answer with the check's output (#903).
- [docs/tools.md](docs/tools.md#compare_publications) describes `compare_publications`, with a worked example
  for physicians (#903).
- CROI's abstracts join the conference abstract index. `health-data-registry crawl-listing croi_abstracts_index`
  crawls CROI's own abstract search at its robots.txt pace (one request every 120 s), in slices of a set number of
  requests that resume where the last one stopped, into two private stores: titles, authors, sessions, links and
  word-rule tags in one, the abstract text in the other. A year is stored only once every abstract CROI's search
  lists for it has been read. Poster PDFs are linked, never fetched, and nothing from CROI is ever in a public
  release. Once a year is stored, find_prior_work lists CROI's abstracts beside IDWeek's, SHEA's, APIC's and ICID's,
  each with its link on CROI's site; the text is never shown. The scheduled CROI crawl now runs this command
  instead of skipping, and fails in plain words when it has no Hugging Face token.
- Dataset discovery (ADR 0025, proposed): `health-data-registry discover` and a weekly workflow list the public
  datasets of the portals in `control_plane/discovery.yaml` (data.cdc.gov first), mark the ones the catalog already
  holds, and ask an automated screen about each new or changed one. The run goes to the private ops dataset
  `health-data-registry-ops-source-index` under `discovery/`. The screen's answers are a suggestion for a reviewer,
  never a fact; how current a dataset is comes from the publisher's own date; a dataset that may hold one row per
  person is marked and listed by name and columns only. Nothing is loaded. The tool that shows the list comes next.
- `find_unloaded_data` (ADR 0025): the public data that exists but isn't loaded here yet, from the weekly check of
  CDC's data portal and the maintainer's own list of Michigan sources. For each source: what it is and who publishes
  it, how current it is in the publisher's words ('CDC says "Weekly"; last updated in September 2026'), whether it
  may be the same data as a source already loaded, whether it may hold one row per person (then only its name and
  columns are shown), and an automated screen's rating, labelled as a suggestion not yet reviewed by a person. Codes
  and scores appear only in JSON answers. The Scope my area helper uses it for the parts of a question the loaded
  sources don't cover.
- The "Refine my hypothesis" helper now sets the closest studies from the search side by side (#907). The table
  has one row per study, with its population, place and setting, case definition, reporting period, units, how
  cases were found, whether its figures are observed or modelled, and its primary source. Where two of them, or
  one and the registry data, seem to disagree, a second table checks those points for both and notes when they may
  draw on the same underlying data. Each pair is labelled in plain words: "background only", "not yet known
  whether these measure the same thing" or "possibly comparable". A broader GBD cause or pathogen group, or a count
  from hospitals set against a count for a whole reporting area, is background only and never an equal number. A
  reason for a difference is given as a possibility, never as the answer. Both tables are saved with the
  hypothesis card.
- The "Refine my hypothesis" helper now keeps a search log while checking that a question is new (#907), as a
  table in the same artifact as the hypothesis card. It has one row per search, including searches that failed or
  whose tool isn't connected. Each row gives the tool, date, exact search words and filters, which conferences and
  years were searched, how many results came back, and which records were read and kept. Each record is listed
  once by its DOI or PMID, or else by its conference, year and abstract number. A conference abstract and a later
  paper are linked for the clinician to check, never merged. The log holds no patient information or passwords,
  and nothing is logged on the server.
- `find_prior_work` now says, for each conference, which years it searched, how many abstracts matched and which
  years the index doesn't hold (#907). With no years asked, it checks against the years the catalog lists. When any
  part went unsearched, the answer says a study missing from the list may still exist. A search with no match says
  it doesn't show the topic is unstudied, and the "Check it's new" step never calls a question new when part of the
  index wasn't searched. In JSON, `search_outcome` and `search_coverage` carry the same record for a client's
  search log.
- `compare_publications(worksheet=true)` adds a review worksheet. It sets out the scope and pairing rules and what
  each printing counts. It shows the publisher's national row separately. For the areas with a number in both
  tables it gives the up, down and unchanged counts and the median change. It also gives the total size of the
  changes, labelled "a size of revision, not a count of patients". All changes are listed by size, and areas are
  ranked by case count in each table, with ties stated. The same figures are repeated with each area left out in
  turn. `drop_largest` (for example `[1, 3]`) also shows them without the 1 and the 3 areas with the largest
  changes. Areas that are unpaired, flagged or newly numeric are kept apart. It ends with what the data cannot
  establish and a next step. It works out no percentage and concludes nothing. A long answer carries it on page 1
  only (#909).
- `suggest_datasets` says in plain words how much of your question public data here can answer: the best
  available answer and where to get it, then the one or two gaps that change how you'd read it, such as "No public
  source here breaks C. auris (clinical cases) down by county; CDC NNDSS Weekly Data's figure for Michigan as a
  whole is the closest: use get_series for Michigan." A gap is never given as zero cases (#904).
- `suggest_datasets` has a new `role` column after `what_it_supports`, saying what each source adds to your
  question (#904). `direct` means it holds the figure you asked for. `supporting` means it is read beside a direct
  answer, such as the Census population that is the denominator of a crude rate, or a covariate. `context` means
  it is related but not the figure asked. `unknown` means the source doesn't yet say enough (its places, for
  example) to tell, and `none` means it doesn't answer. The columns before it are unchanged, so a reader that looks
  columns up by name keeps working; a question about papers or abstracts gets the column too.
- find_prior_work shows a short excerpt of each CROI abstract beside its link: the opening words, cut to the excerpt
  limit CROI's text contract declares, never the whole text. The text stays in its private store; query_sql never reads
  that table, and it never reaches a public release.
- find_prior_work's search record (#907) also names the years held only in part (a sample harvest), and its JSON
  gives each conference year's status (`search_years`: indexed, index_incomplete or not_indexed). When nothing
  matches and a year asked for that the catalog lists isn't fully indexed, the answer says so (`index_incomplete`)
  instead of "no match". For CROI, the answer says when search words were matched in titles only.
- CROI's abstracts are modelled in the private-tier dbt build, beside the DOI-keyed research abstracts:
  `fct_croi_abstracts` (one row per abstract number and year), `fct_croi_abstract_tags`, and
  `fct_croi_abstract_texts`, which lists the abstracts whose text is held without the text.
- Semantic models can declare a dimension holding several values a row (`separator`, the abstracts' word-rule tags)
  and the keys they share (`entities`, e.g. `croi_abstract`); validate checks both. A count grouped by such a
  dimension counts each abstract once under each of its tags and says those rows overlap. CROI's semantic model
  counts abstracts by number and year (`abstract_count`).
- `describe_dataset` says what each figure is and isn't, column by column, where the dataset's contract says so.
  With `fmt="json"` it also names each series' metric, column, unit, filters and time grain, and the metrics its
  subgroup and group answers read, so you can check that two sources count the same thing before comparing them.
- `docs/dev/research-connectors-test.md`: a manual test of the "Refine my hypothesis" workflow with the connectors a
  clinician has authorized (#907). It covers a known positive, a covered year with no match, a year the index
  doesn't hold, a connector that isn't connected, and the two comparison tables. It also covers how to record a
  deployed run apart from CI's synthetic checks.

### Changed

- `compare_publications` gains nine columns, from `final_table` to `final_retrieved_at`, before `source_id` and
  `retrieved_at`, so those two move nine places to the right in CSV.
- NNDSS weekly C. auris answers now say what each year's count holds: confirmed and probable clinical cases through
  2022, confirmed cases only from 2023 under CDC's 2023 case definition (CSTE 22-ID-05). `get_series` and
  `get_aligned_with_gbd` fill each row's `case_status` (and, from 2023, `case_definition`) by its year, and an answer
  spanning 2022 and 2023 says the years are not one series. The 2022 figure printed in the 2023 table says CDC
  doesn't state which status it counts. A C. auris trend is split at 2023 (#299).
- The NNDSS weekly contract (0.6.0) names how CDC assigns a case to a reporting area (the jurisdiction that sends
  it, by country of usual residence), quotes CDC's public-domain statement for the licence, and links the 2023
  C. auris case definition.
- When a tool can't answer, its plain-text reply now reads as sentences only: what happened, "What to do next:" and
  any close spellings, nearest places or other sources under their own plain headings. It no longer prints a
  status code or field names (`refused: …`, `next_step: …`, `did_you_mean: …`), and next steps no longer name
  fields. JSON replies keep `refused` and `next_step` for programs (#949).
- Each private store's catalog entry now says what the store holds (#768): `private_store: records` for the
  publisher's records as sent, which the source's models read on each question (MDHHS STI county tables), or
  `private_store: rows` for rows by contract column that the tools read themselves (the four conference abstract
  indexes). Before, the kind followed from whether the entry also declared `models` or `dbt_models`, so removing one
  of those could quietly switch how a store was read. Now `validate` refuses an entry whose kind doesn't fit its
  models, and a store of rows that says nowhere where its models are. Each new partition's manifest records its
  kind. An answer leaves out a partition that holds the other kind and says so in a note, and a private-tier dbt
  build and its pin leave it out too, with a warning. Partitions stored earlier are read as before: their kind
  follows from whether their manifest names the pages they were read from.

### Fixed

- `suggest_datasets` no longer says the registry has no data for a condition it lists, and gives one next step for
  a gap instead of two that disagree.
- A C. auris question names the series it asked for: the clinical cases, or the screening (colonisation) cases,
  said to be screening detections rather than incidence, with the clinical figure beside them.
- A question about C. auris isolates or antifungal susceptibility no longer marks NNDSS case counts as able to
  answer it. They count cases in people, so they are shown as context.
- A crude-rate question names the Census population as the denominator. It says plainly when the ages the case
  counts cover aren't declared, and leaves out a population of other ages.
- A county question that only state figures can answer keeps the state source as context, with a note naming the
  missing county coverage and how to get the state's figure.

## [0.1.0] - 2026-12-12

The first tagged release. Deploying it moves the hosted connector
(https://jtouley-health-data-registry-mcp.hf.space/mcp) from the code of 24 Nov 2026 to this version. The hosted
connector answers from every source whose licence lets it be republished and whose data is in the open data hub's
release it reads. A source that hasn't yet passed the registry's automated test questions is answered all the same,
with one short note saying so (#837). The hub's current release, of 25 Nov 2026, holds five sources: CDC NNDSS weekly,
NHSN antimicrobial resistance, RESP-NET, HAICViz C. difficile and Census county population. Every other catalogued
source is listed and says it isn't in that release yet; the next hub release brings them in, and the server on your
own computer reads them now. Sources whose terms forbid copying (WHO, the Detroit and Michigan health departments)
are read live for each question.

This section is a summary. Every change in 0.1.0, 275 entries, is listed in
[CHANGELOG.md](https://github.com/jtouley/health-data-registry/blob/v0.1.0/CHANGELOG.md#every-change-in-010) under
"Every change in 0.1.0".

### Added

- The hosted connector for Claude (https://jtouley-health-data-registry-mcp.hf.space/mcp): read-only, no sign-in,
  answering from tagged releases of the open data hub and from live reads of restricted sources. It keeps rate
  limits per conversation and overall, and logs no question: only which tool ran, its outcome and how long it took.
- About 60 catalogued public sources, each a draft until it passes its go-live checks. They cover CDC's NNDSS weekly
  and annual tables, NHSN antimicrobial resistance, RESP-NET, the Emerging Infections Program (HAICViz, ABCs,
  FoodNet), ArboNET, NORS, NSSP, wastewater, NREVSS, STI, tuberculosis, HIV, viral hepatitis, Lyme disease and
  vaccination coverage (NIS-Teen, AdultVaxView, FluVaxView, SchoolVaxView and others). They also cover NCHS death
  counts, CMS hospital infection measures, Census population as the denominator of rates, CDC/ATSDR's Social
  Vulnerability Index as a covariate, WHO tuberculosis and HIV estimates, Detroit and Michigan health department
  data, and the IDWeek, SHEA Spring, APIC and ICID conference abstracts.
- Data tools: `list_sources`, `search_datasets`, `describe_dataset`, `suggest_datasets`, `get_series` (by sex, age
  group or race and ethnicity where the publisher splits its figures that way), `get_aligned_with_gbd`,
  `get_provenance`, `list_caveats` and a guarded, read-only `query_sql`.
- Analysis tools with 95% intervals: `get_rate`, `compare_rates`, `get_trend`, `age_adjust` and `check_signal`.
  Each figure is labelled as computed here, beside the publisher's own rates, percents and estimates.
- `find_prior_work` searches the conference abstract index; `get_publication_outlook` and `choose_output_format`
  help plan an abstract or a paper.
- Topic data products for STI, enteric and foodborne infections, HAI and AMR, US notifiable diseases,
  vaccine-preventable diseases, vector-borne and zoonotic diseases, viral hepatitis and tuberculosis.
- Provenance with every answer: the source's address, when it was fetched, the raw file's hash and the version.
  Sources whose terms forbid copying (WHO, michigan.gov) are read live for each question and never stored.
- Ways to install: the hosted connector with a one-click link, a Claude plugin and its marketplace, a Claude
  Projects kit, an npm launcher and a Claude Desktop extension (`.mcpb`).

### Changed

- Every row a publisher sent is returned with its flag and what the flag means; a dash is never turned into 0, and
  published uncertainty ranges are always shown (ADR 0018). Where a figure may mislead, the answer says so in
  plain words.
- Long answers come in pages instead of being refused.
- Answers describe a draft source in a physician's words, and don't volunteer how current a copy is (ADR 0022):
  `describe_dataset` and `get_provenance` say so when asked.

### Fixed

- `get_rate` for the United States answers on the hosted connector (2023 legionellosis: 2.034 per 100,000), and
  answers from a live source when a source that isn't live yet also has the condition (#713).
- `list_sources` answers on the hosted connector, one short row per source, instead of being refused as too long
  (#789).
- NHSN antimicrobial resistance and Detroit's annual dashboard load again.
- `suggest_datasets` judges a source by its own declared places and years, names the years it lacks, and routes a
  long question about ten times faster.
- A question about Detroit and Wayne County together no longer rules out the Detroit Health Department's data
  because Wayne County is named beside it (#725).

### For contributors

- The full list covers the changes to CI, the Trusted gate, the go-live eval, the dbt transform layer, the crawler
  factory and the release workflow, which this summary leaves out.

## Every change in 0.1.0

Every entry from the changelog fragments released in 0.1.0, by section.

### Security

- Mutation tests block nothing (hard rule 13): the v-tag release, the Space deploy and the weekly hub publish no
  longer wait for a nightly mutation run. Instead each waits for one shared check
  (`.github/workflows/verify-main-ci.yml`): its commit is on main and CI passed on it, and, for the release and the
  deploy, the ref is a `vX.Y.Z` tag. The v-tag release had no such check before, and the hub publish now has one
  too.
- `query_sql` counts rows in more ways and adds up the counts a source says add up, and nothing else (sql_guard
  stays one read-only SELECT with allowlisted functions). A sum whose every row gives only 0 or 1, such as
  `SUM(CASE WHEN deaths IS NULL THEN 1 ELSE 0 END)` or `SUM((x)::INT)`, counts rows like `COUNT(*)`, so it may
  group by a flag, group, level or place; any other sum is held to every rule, and every column it reads, tested or
  not, stops it on an empty value. A count a semantic model marks additive across a dimension (`additive_measures`:
  NCHS's weekly deaths and deaths from all causes across weeks, with the cause and group pinned) may be summed
  across it, and describe_dataset lists it; a percent, a sum of ratios, and a sum across causes or groups are still
  refused. A count with a declared suppression (`suppressed: {low, high, flag}`: NCHS's 1 to 9, flagged in
  `suppressed`, checked against the contract's unreliableRule) is summed as a lower bound when the sum is a whole
  output column that nothing else in the query reads, with the flagged rows it left out counted beside it
  (`deaths_suppressed_rows`) and the range in the method; an empty value without the flag, and any other sum of
  it, still stops on an empty value. An output name written without AS that is a date word (`COUNT(*) weeks`) is
  refused with the fix (`COUNT(*) AS weeks`); the query is never rewritten. NCHS semantic model 0.3.0.
- `query_sql` refuses queries that could build values too large to answer safely (#74): `lpad`/`rpad` lengths
  over 1,000, `string_agg`/`list`/`array_agg` and the other ways to gather a whole column into one value
  (`ARRAY(SELECT ...)`, `max`/`min`/`arg_max`/`arg_min` with a count), `levenshtein`, recursive `WITH`,
  non-literal `replace` replacements and `strftime` formats, and any one value that `||`, `concat`, `replace`,
  splitting, lists or structs could grow more than 256-fold. Growth is counted per value, through CTEs and
  subqueries, so separate columns and conditions don't add up against each other. Each refusal says what to ask
  instead, and `query_sql` passes that next step on.
- `query_sql` refuses any query that reaches two sources with no declared join in any part of it, including each
  branch of a `UNION`, `INTERSECT` or `EXCEPT`, every subquery and every CTE (#74).
- The lake is never read from the working folder: it is `$HDR_LAKE` (a full path) or a per-user data folder.
  Each time the server connects, it checks each lake snapshot's dataset id, snapshot id, contract version and
  review status, that its folder and files belong to the current user and can't be changed by others (on Unix),
  and that `data.duckdb` is a regular file with the sha256 in its manifest. A snapshot that fails, or can't be
  read, is refused in plain words; the others still answer. DuckDB then reads the file by its path, so a change
  made after that check is read until the next reconnect. The manifest sits beside the data, so these hashes
  catch damage, not tampering. A file is hashed once per server process and again only when its size, times or
  inode change. `export-public` checks `data.duckdb` and `data.parquet` the same way before publishing, and
  compares the copy it publishes. Cached hub files are checked again each time the server reconnects (#74).
  Snapshots built before this change have no file fingerprints and must be rebuilt with `refresh`.
- A snapshot's or live read's manifest no longer lets a page's provenance replace the method's own `type`, `digest`
  or `requests` (hard rule 8). Both the stored load and the live read now build the method with
  `store.method_record`, which refuses a page provenance key that names one of them instead of writing over it
  (#641). The crawl and the live read refuse a clashing page as it arrives, before its bytes are written or later
  pages are requested, and a live read gives its own refusal (`method_provenance_clash`) that asks for a
  maintainer's fix rather than saying the publisher could not be reached. No adapter sends such a key today, so no
  manifest changes.
- The whole `resolve` step (ADR 0016 section 4) moved out of `https_file` into the shared adapter core:
  `adapters.resolve_file` fetches the metadata at `api_url`, runs the extension and fetches the link it names, so a
  type that takes `resolve` never holds the link and has no switch that widens its check. The link is held to the
  entry's own hosts and `scope_paths` alone (`access.in_declared_scope`, which replaces `https_file`'s own copy of
  that check), every hop is checked before it is asked for, the normalised URL that was checked is the one asked
  for, and the address each answer came from is checked again. A test reads through every type that takes
  `resolve` and fails if it reaches a link outside `scope_paths`. No source reads differently (#640).
- A catalog entry's `scope_paths` pattern must now start with a literal first path segment shared by every
  alternative in it (`/provider-data/`, `/view/`, or a whole literal path such as `/search`), or the catalog refuses
  to load. The check reads the pattern's structure, so a catch-all such as `/.*` or `/view/x|/[^a].*` is refused.
  These patterns are the whole limit on a link that publisher metadata names, so a catch-all would have put every
  path on the host in scope. A folder-wide pattern such as `/provider-data/.*` is still allowed and is the catalog
  reviewer's call. A pattern with a space, line break or control character is refused too. Every pattern in the
  catalog today passes (#560).

### Added

- Source `nchs_covid_deaths_week_state`: NCHS's Provisional COVID-19 Death Counts by Week Ending Date and State
  (data.cdc.gov r8kw-7aab, updated weekly). Deaths involving COVID-19, pneumonia and influenza, and deaths from all
  causes, for each state, the District of Columbia, New York City, Puerto Rico and the United States, by week, month,
  year and since 2020, with NCHS's percent of expected deaths as published. The yearly rows feed get_rate,
  compare_rates and get_trend as crude, all-ages death rates with Census denominators (no age groups, so nothing
  is age-adjusted). Counts from 1 to 9 are suppressed by NCHS and kept empty with its note, never zero. New York
  without New York City is never rated against the whole state. Catalog entry, draft ODCS contract (0.1.0),
  semantic model, ODPS port, generated staging, intermediate and fact (fct_nchs_covid_deaths_week_state, keyed to
  state FIPS place keys), dbt unit tests, a synthetic fixture, offline tests and a live check.
- Contracts can declare `periodThrough` on a year column: the date column holding the last day each row's figure
  covers. A year whose figure stops before 31 December (NCHS's year in progress) then says "provisional: covers only
  through <date>, not the whole year" on every answer row, get_rate's and a suppressed row's included; the figure is
  never changed. get_trend leaves that year out of the fit and shows it on its own row, as it does a running total,
  and get_rate and compare_rates say that its rate sets part of a year's count against a whole year's population.
  `validate` refuses periodThrough beside periodMarks or on a column that is not a yearly time dimension.
- A count measure's suppression note (the semantic model's `suppressed.flag`, such as NCHS's row-level footnote) is
  that measure's flag only where its own cell is empty, so a published count never carries a note about another
  cell, and every suppressed cause carries it.
- ADR 0020 (proposed, for the maintainer's review): answer with what we hold, through contracted layers, one
  ontology, one quality engine and a router. The router would fall back layer by layer and reply "no data held"
  only when nothing held can answer the question, and the evaluation would track that share. Every answer would read
  one gate-passed build and name its layer and its checks. Facts span all the data, and data products are curated
  views. Checks at every layer come from one factory. `dim_place` and declared coverage are the only place keys.
  Routing comes from each layer's declared question kinds. Sources a session finds that we don't hold are logged,
  and an agent session drafts their pull requests through the factory (#285). Its context section describes
  `main` as of 11 Dec 2026. No code changes (#283).
- The mart `fct_cdc_abcs_pneumococcal` for CDC's ABCs invasive pneumococcal disease table (#283), generated from
  its model contract: every published cell (case and death rates by age and race, rates by vaccine serotype group
  and age, counts, syndromes and antibiotic resistance) with whether it was published, CDC's labelled totals
  flagged and never added, and on every row the place (the ABCs surveillance areas, pooled surveillance sites,
  never a state or the nation), the year grain, that CDC gives no interval, and CDC's 2010 change in how missing
  data are handled (to multiple imputation). The catalog's geography is now `surveillance_sites`, the level
  `list_sources`' `geography_level` filter takes, so the filter finds it and `suggest_datasets` describes it as
  pooled surveillance sites, as it does the other Emerging Infections Program source.
- A routing check (`eval/routing.py`, `.github/workflows/routing.yml`): on a pull request that can change
  routing, `search_datasets` and `suggest_datasets` rank each question's expected datasets on main and on the
  change, and the check fails if any question ranks lower (recall@5, hit@1 or MRR). It takes seconds, needs no
  Claude API key, and stores no baseline. DEV is the GraphRAG lab's 60 questions (`eval/dev/routing_dev.jsonl`),
  now public; a held-out set, sealed with age like TEST, is registered in `eval/routing.py` once written. A pull
  request runs DEV only; the sealed set runs only on main, after each merge (the whole push in one comparison)
  and nightly, in the `eval` environment, never by hand, so no pull request's code sees it before review and no
  approval is needed. Totals only, for the maintainer; a failed run on main comments on a tracking issue.
- Every hub release carries `build.json`, the build manifest of the transform build behind it: the snapshot ids
  and raw file hashes it read, the contract and semantic model versions and hashes, the code commit, the dbt and
  DuckDB versions, the dbt settings, and the quality checks it passed. The same inputs always give the same file,
  byte for byte. `get_provenance` names the build and the file's fingerprint (ADR 0017).
- RESP-NET clinical percents far from their other seasons are named: FluSurv-NET's 2025-26 percent admitted to
  intensive care (72.8, against 13 to 18 in every other season) and on mechanical ventilation (50.2) now carry a
  warning check, `overall_clinical_percent_far_from_other_seasons`, which compares each figure only with the same
  network, site and kind of period in other seasons. Answers qualify them and never drop or change them; why is an
  open question for CDC's notes. The 0.0 clinical percents of the season under way get an open question too: a
  real zero, too few patients, or not yet reported? Contract 0.2.0, a rules change: hosted RESP-NET answers stop
  until a rebuilt release passes the release gate and the go-live runs (hard rule 17); no re-pull is needed.
- New source, draft (contract not yet reviewed): `cdc_foodnet_annual`, CDC FoodNet's laboratory-diagnosed infections
  and incidence per 100,000 for Campylobacter, Cryptosporidium (to 2017), Cyclospora, Listeria, Salmonella, Shigella,
  STEC, Vibrio and Yersinia, 1996-2024, for all FoodNet sites, by site and by age group, from FoodNet Fast's annual
  summaries (wwwn.cdc.gov, one JSON document per year). Every answer names the FoodNet surveillance sites and says
  they are never a state or the nation. Its series are gated (incidence, rate, FoodNet, active surveillance), so a
  plain pathogen question still goes to NNDSS, BEAM and NORS. CDC's 2024 Campylobacter change (culture-diagnosed
  only, not comparable with earlier years) is the first dated `caseDefinitions` entry, and get_trend now splits a
  publisher's own rates at such a change, as it already did for counts. The `https_file` type gains a `json` format
  (named arrays of flat records, every number kept as the document's text) and `query_years` (one document per
  year, each checked to state the year asked); a repeated or blank key, an empty named array, or more than
  `max_rows` records across all the years together is refused. compare_rates across two years of a publisher's own
  rates now says when a dated case-definition change falls between them. Mart `fct_cdc_foodnet_annual`, generated
  from its model contract, with each row's own yearly document address and sha256. The new defaulted `https_file`
  config fields change the method digest of `cdc_sti_annual` and `cdc_svi_county`, so their next refresh builds a
  new snapshot with the same values (#603).
- New source, draft (contract not yet reviewed): `cdc_arbonet_wnv`, human West Nile virus disease cases reported to
  CDC's ArboNET by state of residence and year (probably of illness onset), 1999-2025, for all disease cases and for
  neuroinvasive disease cases, from the CSV behind the state map of CDC's West Nile virus historic data page, read
  as config on the `https_file` type. Neuroinvasive disease is its own series, so "how many neuroinvasive West Nile
  cases did Michigan have each year?" is answered by year; CDC's cumulative 1999-2025 rows are flagged as total
  rows. Mart `fct_cdc_arbonet_wnv`, generated from its model contract.
- New source, draft (contract not yet reviewed): `cdc_sti_annual`, reported cases of chlamydia, gonorrhea and
  total syphilis (all stages and congenital) in the United States by year, 2015-2024, from the data files of CDC's
  Sexually Transmitted Infections Surveillance, 2024 (Provisional): one member of CDC's zip, read as config on the
  `https_file` type. National only, so get_rate, get_trend and compare_rates answer for the United States with the
  Census denominator. The year stays as CDC writes it: every answer row for '2024*' quotes CDC's footnote that 2024 is
  provisional (a new contract property, `periodMarks`), and the analyses read it as 2024. The file's bytes are
  pinned, and a rule fails any load from another address or changed bytes. Mart `fct_cdc_sti_annual`, generated
  from its model contract.
- New source, draft (contract not yet reviewed): `cdc_nndss_annual_tables`, NNDSS's finalized annual Table 2
  for 2023 (Tables 2a to 2u), reported cases of each notifiable infectious disease by reporting area, read from
  CDC's PDF documents on CDC Stacks. The `pdf_table` adapter now reads ruled tables with multi-level headers, and
  a `printed_line` extension parses printed lines. Condition names are CDC's printed headers with their
  footnote marks; CDC's legend codes are kept beside the count, and '—' reads as not reported, with no number filled in
  (whether CDC's totals count it as 0 is an open question).
  C. auris screening counts are returned as published, with no rate per 100,000 (the same CDC case definition as
  the weekly table). New York State excluding New York City is marked as a partial place. Mart
  `fct_cdc_nndss_annual_tables`, generated from its model contract.
- New source, draft (contract not yet reviewed): `cdc_nwss_wval`, CDC's weekly wastewater viral activity level
  (WVAL) for SARS-CoV-2, influenza A and RSV at each NWSS sampling site, with CDC's category and per-virus
  cut-offs (data.cdc.gov atcp-73re), on the existing Socrata adapter, with a fact model `fct_cdc_nwss_wval`. Read
  by sampling site and only for questions about wastewater; no state or national figure is made from the sites.
- New source, draft (contract not yet reviewed): `cdc_arln_cauris`, CDC's AR Lab Network testing of Candida auris
  isolates for antifungal resistance (ARPSP C. Auris, data.cdc.gov mdwz-ar4b), by drug, year and state, on the
  existing Socrata adapter. Isolates tested are not cases or people, so no rate per 100,000 is built from them; the
  share resistant is read as CDC publishes it, a proportion from 0 to 1, and its series answer only a question
  about resistance, antifungals or the AR Lab Network ("Candida auris", "C. auris" and "Candidozyma auris" all
  name it). Rows are never added across drugs, and the United States row is marked as the total. Whose state a row
  is stays an open question, so rows are not keyed to GBD locations until the maintainer settles it. Mart
  `fct_cdc_arln_cauris`, generated from its model contract.
- New source, draft (contract not yet reviewed): `cdc_svi_county`, the CDC/ATSDR Social Vulnerability Index 2022
  for every US county, the first covariate under the widened hard rule 11 (ADR 0019). Read from svi.cdc.gov as
  config on the `https_file` type, with no new adapter code. It has no conditions and no series, so it never
  answers a question on its own and its ACS population is never a denominator. `suggest_datasets` offers it only
  beside an infectious-disease source that fits and reports by county, or as unknown beside one whose fit is
  unknown; `search_datasets` and `describe_dataset` say it is read beside an infectious-disease rate for the same
  places; and the registry refuses a covariate with a series, conditions or a disease area. Ranks are read as
  published, -999 becomes no value, and the `dim_cdc_svi_county` mart keys them by county FIPS with the edition
  and ranking scope on every row; a load from any file but the SVI 2022 U.S. county file fails its contract.
- New source, draft: `cdc_adult_vax_coverage`, AdultVaxView (BRFSS) pneumococcal, tetanus (Td or Tdap, and Tdap)
  and shingles vaccination coverage among adults, by place (nation, HHS region, state, local area, county), survey
  year, age group and race and Hispanic origin (data.cdc.gov aetd-68ew). Read as published and never added; the
  symbols '*' and 'NR' are no value, never zero, kept beside the number; the 95% interval stays as published text
  (#172). It answers only vaccination questions: a plain "tetanus" question doesn't get it.
- Mart `fct_cdc_adult_vax_coverage`: every row kept, the published estimate and interval as sent, and a
  `value_status` that names the symbol CDC published instead of a number (trimmed, or 'nothing' for an empty text).
  Two warnings watch the `dose` field the series match exactly: a row that leaves it out, and a dose on a
  non-tetanus row.
- New source, draft (contract not yet reviewed): `cdc_abcs_pneumococcal`, CDC's Active Bacterial Core surveillance
  figures
  for invasive Streptococcus pneumoniae disease since 1997 (case and death rates, vaccine serotype-group rates,
  counts, syndromes and antibiotic resistance; data.cdc.gov en3s-hzsr), on the existing Socrata adapter. Every
  figure is for the ABCs surveillance areas, never called a national or state figure, and nothing is added. It has no
  GBD cause yet: `get_aligned_with_gbd` says so rather than labelling every figure as lower respiratory infection.
- Source `cdc_beam_report`: CDC's BEAM Dashboard report data (data.cdc.gov jbhn-e8xn), monthly Salmonella, STEC,
  Campylobacter, Shigella and Vibrio isolates by state, source type (human, food, animal, environment), isolation
  site and serotype or species, with outbreak-associated isolates, new multistate outbreaks and isolates analysed
  by NARMS. Config on the existing `socrata` adapter, with a draft contract, semantic model, generated staging and
  intermediate, and a fact (`fct_cdc_beam_report`) generated from its model contract. Isolates from people are
  added only within one pathogen; food, animal and environment isolates are never added to them. The column CDC
  labels as a percent of isolates with clinically important antimicrobial resistance is kept as published and
  never read as a percent (its values look like counts: an open question for CDC). The few rows coded 'US' carry
  a note that they are not a national total.
- `choose_output_format` (CLI `choose-output-format`) and the "Which format should I aim for?" helper: for one
  project, which output fits now (conference abstract or poster, research letter or brief report, full original
  manuscript, or viewpoint or perspective), from structured answers only. It gives each format's probability of
  ranking first: the share of 10,000 reasonable weightings under which it comes first (fixed-seed draws of
  Dirichlet weights around the rubric's and Beta posteriors of sourced rates). It also gives a confidence, review
  advice, the weight change that would flip the choice, and one sourced Score per criterion. Unknown rates are left out
  for every format and named, never imputed. The rubric (`format_rubric.yaml`) is a draft awaiting maintainer
  review, and `validate` refuses any weight, rule or limit without a source. The publication outlook's rule
  now says its base rate may inform how formats are compared for one project, and is still never used to rank
  ideas, fellows or projects.
- New source, draft (contract not yet reviewed): `who_gho_hiv_incidence`, WHO's estimated new HIV infections per
  1000 uninfected population with its uncertainty bounds, by country, WHO region and the globe and by sex (GHO
  indicator SDGHIV), on the existing WHO GHO adapter. Read live per question, never stored or published, with
  WHO's dataset terms on every answer (hard rule 10). Both sexes is WHO's own estimate and is never built by
  adding females and males.
- New source, draft (contract not yet reviewed): `cdc_nhsn_hrd`, CDC's NHSN Weekly Hospital Respiratory Data by
  jurisdiction (data.cdc.gov ua7e-t2fy, the release CDC calls final for each week): new hospital admissions with
  confirmed COVID-19, influenza and RSV, patients in hospital and ICU, bed use, and the percent of hospitals reporting
  each figure, for the nation, CDC's ten regions, the states, DC and territories. All 322 of CDC's columns are in
  the contract, described from CDC's own column codebook; the USA and Region rows are marked as CDC's totals and
  never summed; an empty cell stays empty. Staging, intermediate and a generated mart (`fct_cdc_nhsn_hrd`, with
  `release_status` on every row), and synthetic fixtures for CI's dbt build.
- A Socrata source can declare `socrata: {select: all}` in its catalog entry to fetch every column the publisher
  serves, for a contract whose column list is too long for one link (the fetcher's 4,096-character limit);
  staging still reads only the contract's columns. Without it, such a contract is refused before the first page,
  in plain words naming the setting. The choice is made once per load, and declaring it is part of the source's
  method digest; existing Socrata sources keep theirs.
- A contract is shown as reviewed only when a maintainer records the review of its exact text with
  `health-data-registry decide review`; every answer and `list_caveats` read that record, not the snapshot. A
  hosted release built with an earlier contract version is read only when a maintainer's compatibility decision
  names that exact contract text, and only across a metadata change (descriptions and other words for people).
  Decisions are an append-only log written only by the maintainer's audited `decide` command, exported with its
  sha256 to `control_plane/owner_decisions/` (with an ODCS contract) and read by the registry, the hub, the release
  gate, `validate` and dbt. The hand-kept `hub.COMPATIBLE_CONTRACTS` is gone. If the export can't be read, the
  server reads no decisions and says so on every answer. Release and snapshot manifests now record the sha256 of
  the contract they were built with, and a release gate build id now includes the export's sha256, so build ids
  differ from those computed before for the same inputs.
- `make contract-versions` (also in CI's Checks job, the merge queue and `make precheck`): every changed contract
  needs a version bump whose size matches its change class in `contracts/_change_classes.yaml` (patch for
  metadata; minor or major for rules, terms or schema); every new owner decision is reclassified from git
  history; the export and the class config each change only in a pull request of their own.
- New source, draft (contract not yet reviewed): `cdc_fluvaxview_coverage`, CDC's FluVaxView influenza vaccination
  coverage for everyone 6 months and older (data.cdc.gov vh55-3he6), from NIS-Flu (children) and BRFSS (adults),
  by season since 2009-10, month, place (nation, HHS regions, states, CDC's local areas; counties for adults) and
  age or race and ethnicity group, on the existing Socrata adapter. The series read each season's estimate through
  May for everyone 6 months and older, children, adults and adults 65 and older, and answer only a question about
  vaccination. CDC's code is kept wherever it published no estimate (NR with its footnote mark, NA), never a zero.
  CDC's 95% interval is kept as the text CDC wrote ('25.0 to 33.4 ‡'); the dbt fact `fct_cdc_fluvaxview_coverage`
  also carries its two ends as numbers, and get_series will show them once the staging split (#172) lands.
  CDC publishes the 2023-24 season under other labels for everyone 6 months and older, adults and adults 65 and
  older, so those series have no 2023-24 row until a maintainer confirms the labels name the same groups (a caveat
  says so). The fact names its columns as the other facts do (place, place_kind, season, value_status,
  period_grain) and keys each state and county by its FIPS code (place_key), so two counties of the same name never
  share a key.
- New source, draft (contract not yet reviewed): `cdc_nors_outbreaks`, CDC's National Outbreak Reporting System
  foodborne, waterborne and enteric disease outbreaks, one row per outbreak with its etiology, setting, mode of
  transmission and illnesses, hospitalisations and deaths, by state of exposure (data.cdc.gov 5xkq-dg7x), on the
  existing Socrata adapter, with the mart `fct_cdc_nors_outbreaks` generated from its model contract. Pathogen
  series (norovirus, Salmonella and four of its serotypes, STEC and O157:H7, Shigella, Campylobacter, Legionella and
  others) add up outbreak illnesses by state and year, and answer only a question about outbreaks ("norovirus
  outbreaks in Michigan"), so a plain disease question still goes to the incidence sources. An outbreak with two
  different pathogens is kept but counted under neither. A serotype series reads the same outbreaks as its parent
  pathogen; the O157:H7 series says that outbreaks published as O157 or O157:NM are not in it. A live check fails
  on any etiology label CDC adds later that fits a series but isn't listed in it. Its caveats say these are outbreak
  illnesses only, and that CDC last updated the table in December 2024 (latest year 2023).
- New source, draft (contract not yet reviewed): `cdc_tb_reporting_areas`, CDC's verified cases of tuberculosis
  disease and incidence rates per 100,000 for the United States and each reporting area in 2023 and 2024, from
  the data table of Reported Tuberculosis in the United States, 2024 (www.cdc.gov), read by the `html_table`
  adapter and pivoted to one row per year in staging. The United States row (the 50 states and DC) is marked as a
  total and never added to the states; New York State is shown without New York City; CDC's blank spacer rows are
  kept, with no place, and say what they are; a load whose United States row no longer reads 'United States1'
  fails its checks, and a year whose areas don't add up to it is flagged. It is CDC's national count of reported cases,
  shown beside WHO's modelled estimate
  (`who_gho_tb_incidence`), never in its place. Its mart `fct_cdc_tb_reporting_areas` is generated from its model
  contract.
- `html_table` tables can number their rows (`row_field`), kept as declared metadata, so rows the publisher
  printed alike stay apart; a name the adapter itself adds, a column of the same name in any case, or a staging
  step's own field is refused. A place label that a contract maps to the same name with only a footnote marker
  after it (`renamedLabels`, such as CDC's 'United States1') now matches that place in `get_series`; a rename to
  any other name never makes a label a whole place. `check-contracts` checks the
  columns a staging pivot reads, not the ones it makes.
- New source, draft (contract not yet reviewed): `cdc_nssp_ed_trajectories`, CDC's weekly percent of emergency
  department
  visits for COVID-19, influenza and RSV with CDC's trend and activity level (NSSP, data.cdc.gov rdmq-nq56), on
  the existing Socrata adapter. State and national answers read CDC's own state and United States rows; county rows
  carry their Health Service Area's shared figure and are never added up.
- New sources, draft (contracts not yet reviewed): CDC's Lyme disease public use aggregated data with geography,
  as three sources because CDC splits them where the case definition changed: `cdc_lyme_county` (2022 onward,
  data.cdc.gov x5j9-wybp), `cdc_lyme_county_2008_2021` (qtbi-xd4i) and `cdc_lyme_county_1992_2007` (84rx-ksgd,
  confirmed cases only), on the existing Socrata adapter. Counts by county of residence, case status, sex and age
  group add up to a state or the nation; CDC's 'Suppressed' labels are kept, and the eras are never joined into
  one trend. A trend over one table says it may cross a case-definition change the contract can't date yet,
  rather than assuming one definition held. Marts `fct_cdc_lyme_county`, `fct_cdc_lyme_county_2008_2021` and
  `fct_cdc_lyme_county_1992_2007`, one fact per source with every row kept, label each row's era and say in words
  whether CDC published its count, state and county.
- New sources, draft: `cdc_covid_adult_coverage` (NIS-FRVM weekly cumulative COVID-19 vaccination coverage and
  intent among adults, by season, place and group; data.cdc.gov ksfb-ug5d) and `cdc_rsv_adult_coverage` (RSV
  vaccination coverage and intent among adults 75 and older and 50 to 74 at high risk, national and by HHS region;
  qeq7-f3ir). Estimates are read as published and never added; the RSV estimate is published as a proportion
  from 0 to 1 and is never rescaled (an open question), so its series' measure is `estimate`, not `percent`, and
  a warning flags any value above 1. A suppressed estimate is no value, never zero, and keeps
  CDC's flag. Both answer only vaccination questions: a plain "COVID-19" or "RSV" question doesn't get them.
- Marts `fct_cdc_covid_adult_coverage` and `fct_cdc_rsv_adult_coverage`: every row kept, CDC's suppression flag as
  published, and a `value_status` that says whether the estimate is there and names CDC's flag beside it, without
  giving the flag a meaning until a maintainer confirms it.
- New source, draft: `nchs_resp_deaths_pct`, NCHS's provisional weekly percent of all deaths among US residents
  involving COVID-19, influenza, RSV or the three combined, by age group, sex and race and Hispanic origin
  (data.cdc.gov 53g5-jf7x). Read as published and never added; a suppressed count (1 to 9) is no value, never zero,
  and keeps NCHS's note. It answers only a question about deaths, however it's worded ("COVID-19 mortality",
  "deaths from RSV"): a plain "COVID-19" question doesn't get it, from `get_series` or `suggest_datasets`.
- Semantic series can list `asked_with` words: a series that names a disease but isn't a measure of it (a percent
  of deaths, vaccination coverage) answers only a question that uses one of them and also names the disease. A
  bare "vaccination" question gets none of them, and an empty entry is refused.
- Marts `fct_cdc_nssp_lab_positivity` and `fct_nchs_resp_deaths_pct`, one fact per source with every
  row kept, the publisher's own notes as published, and a `value_status` that says why a value is empty
  ("suppressed" only where a count is empty too; else "not published").
- Marts `fct_cdc_nndss_weekly`, `fct_cdc_nndss_annual`, `fct_cdc_nrevss_positivity`, `fct_cdc_respnet` and
  `fct_cdc_nssp_ed_trajectories`, generated from their model contracts (0.1.0, draft): every row kept, total rows
  marked, each flag with its meaning, each week on the MMWR calendar. NNDSS's year is read once, in dbt
  (`int_cdc_nndss_weekly_by_mmwr_year`, generated from the semantic model's running-total metric): the
  year-to-date at the last week with a number, with CDC's flag from that same week, whether the whole table has
  reached the year's last week (`year_complete`, `value_kind`), and next year's restated count beside it, never in
  its place, with its own flag, not-reported mark and last week. A restatement read at an earlier week than the
  year's own tables reach is "partial", a 52-week year after a 53-week one included; one whose label next year's
  tables don't have, as written, is "no_matching_row", apart from "not_published". Two published spellings of one
  area in one week are counted (`rows_per_week`) and read in one fixed order, and a data test warns; the period
  model's kinds are tested against the values it writes. CDC's '-' reads "not reported", never a zero, from the
  contract's `noCasesCode` (`<flag>_not_reported`, only on a column that declares one, and never beside a
  published number). NNDSS semantic model 0.3.1: its year and week declare their grains.
- RESP-NET semantic model 0.3.0: series for the cumulative (observed and age-adjusted) rates and the four
  clinical-outcome percents; age groups overlap and are never added; the all-ages label of clinical rows is
  Overall for FluSurv-NET and All for COVID-NET and RSV-NET.
- The hand-written marts of COVID-19 and RSV adult vaccination coverage, the three Lyme disease county tables,
  NHANES infectious disease prevalence, NCHS respiratory deaths, NSSP laboratory positivity and HepTracker are now
  generated from their model contracts (0.2.0) and keyed to the conformed place, condition and time dimensions,
  with the same rows and values as before. Two status labels changed: the coverage label names CDC's suppression
  flag exactly as sent (no longer trimmed), and the Lyme state and county markers ('Suppressed', 'Unknown') are
  read with edge spaces trimmed, while a postal code or FIPS code must match exactly as sent. The coverage facts
  now carry the vaccine; NHANES carries the nation's place key, and NCHS reads it from its jurisdiction column, so a
  row for any other jurisdiction says it is not keyed; HepTracker says which place each row covers and what kind
  (`place_level`: the nation for CDC's Total row, a state or DC, an HHS region such as 'HHS Region 5', or not
  stated for the other groupings); each Lyme fact names its one condition and keys a five-digit county FIPS code
  as `place_key` (US-<FIPS>), saying 'not keyed' on every other row. Their catalog entries no longer declare
  pending dbt models. Status columns can test two things on one row (`all`) and a code's shape (`matches`, exact
  and untrimmed); a concat may read a column an `all` or `matches` branch has shown is filled.
- Marts generated from their model contracts (`make contracts`): `fct_cdc_haicviz_cdi`, `fct_cdc_nhsn_ar_hai`,
  `fct_cdc_schoolvaxview_kindergarten` and the Census population dimension `dim_census_county_pop`. Each keeps
  every row of its intermediate model, renames or derives each column as its contract declares, and declares how
  it will key to the conformed place, condition and time dimensions (`conformedDimensions`, ADR 0020); coverage
  and grain are columns on every row. Their grains are candidate keys, watched by warning-level tests, until a
  maintainer confirms them. A Census row of a summary level outside the file layout gets no FIPS code and no place
  key, so it never joins as a county or a state. NHSN's `value_status` shows CDC's suppression flag first and no
  longer says "no count" where CDC published one. `suggest_datasets` names pooled surveillance sites in plain
  words. A test checks that every catalogued source has staging, intermediate and a keyed mart, or a reasoned
  `dbt_models` declaration in its catalog entry. C. difficile (CDI) gets its breakdown series (onset, sex, age,
  race), CDC's own names for it, and a coverage of the pooled EIP sites, never the United States figure.
- New source, draft (contract not yet reviewed): `cdc_nssp_lab_positivity`, CDC's weekly NSSP commercial
  laboratory NAAT tests, positives and percent positive for COVID-19, influenza and RSV by state (data.cdc.gov
  jqxy-cyu2), on the existing Socrata adapter. Read as published and never added; a count or percent CDC
  suppressed (under 10 tests or 10 positives) is no value, never zero. A national or county question is told the
  table is by state only.
- New source, draft (contract not yet reviewed): `cdc_haicviz_isa`, CDC's Emerging Infections Program case and
  death rates for invasive Staphylococcus aureus since 2005 (HAICViz iSA, data.cdc.gov ssz5-s49e), on the existing
  Socrata adapter. Every rate is for the EIP sites combined, never called a state figure, and nothing is added;
  whether the figures are MRSA only is an open question, so none is called an MRSA rate.
- New source, draft (contract not yet reviewed): `cdc_haicviz_mugsi`, CDC's Emerging Infections Program case and
  death rates for carbapenem-resistant Enterobacterales (CRE) and Acinetobacter baumannii (CRAB) since 2012
  (HAICViz MuGSI, data.cdc.gov v4tm-h8pe), on the existing Socrata adapter. Every rate is for the EIP sites
  combined, never called a state figure, and nothing is added.
- New source, draft (contract not yet reviewed): `cdc_heptracker`, the data behind CDC's HepTracker dashboard
  (data.cdc.gov jkcx-ndu8): hepatitis A, B and C cases reported to NNDSS and viral hepatitis deaths from NVSS,
  2011 onward, nationwide and by state, with counts and rates per 100,000. Every row is shown with CDC's code where
  no number was published (— not reported, U unavailable, N not reportable, S suppressed, UR unreliable); a code is
  never a zero, and nothing is added.
- New source, draft (contract not yet reviewed): `cdc_nhanes_id_prevalence`, NHANES herpes simplex virus type 1
  and 2 antibody seroprevalence for US adults aged 20-49, 1999-2000 to 2017-2018 (data.cdc.gov v7tk-n6v3), with
  NCHS's 95% confidence intervals and reliability flags returned on every row.
- Staging reads a publisher field that holds either a number or a code in its place (HepTracker's counts and
  rates), when the contract declares it (`inlineCodes` on the flag column): the number accepts only a plain
  decimal number, and the flag keeps every other text, trimmed, so a new code (or text such as "NaN") is kept and
  reported instead of stopping the load or vanishing. A contract can declare a numeric field's digit grouping
  (`thousandsSeparator`), and only a value written as whole groups of three loses it ("1,232" is 1232; "1,5" is
  kept as published).
- The crawler factory's core (ADR 0016, step 1 and the types step 2 names). Every source is read by one generic
  adapter type chosen in its catalog entry (`type:`; the older `portal:` is read for one more release and `validate`
  warns about it), configured by that type's strict block, plus named extensions it opts in to. New types:
  `https_file` (csv, xlsx, or one member of a zip; xlsx values as stored with their number format, never the displayed
  text), `html_table` (one table by selector, or a resumable listing of item pages) and `pdf_table` (reports linked
  from an index page, plus facts a report prints once, read by a `parse` extension). `socrata`, `odata` (WHO GHO),
  `https_csv`, `tableau` and `doi` read exactly as before. `pdf_table` reads a table wide (one record per row) or long
  (one record per printed cell, for column headers that change from report to report), and can check a table against
  its own printed totals, recording each row's `failed_checks` as metadata and refusing a document with more failing
  rows than the catalog allows. Every row a document type reads (`pdf_table`, `https_file`, `html_table`) carries its
  document's URL with any key stripped, sha256 and fetch time. A listing crawl checks that each item is of the year
  asked for and carries the number the listing gives it, combines several `parse` extensions on one item page in their
  declared order, and reports a listing that runs out before its own total as incomplete, to resume next run. One
  fetch core: a source reaches only its own hosts and declared paths (catalogued patterns matched whole, on the
  linear-time RE2 engine), config can only slow the pace, robots.txt is reread after 24 hours and its Request-rate
  honoured, keys never reach provenance, and a source stops being crawled only after 8 weeks of continuous failure.
  The row-level guard (hard rule 4) runs on every page of every type, with no way to switch it off. A snapshot's
  identity now includes how its records were read (the type, its config and extensions), so a config-only change
  builds a new snapshot; existing snapshots are rebuilt once on their next refresh.
- From the review of the crawler factory (#148): the new types keep every field a document gives in the raw layer,
  not only the contract's, so a year the codebook doesn't list stops the load instead of being dropped; a
  contract for a type that adds per-row metadata must declare it (and `failed_checks` when it reconciles), and a
  staging step's added key must be in the contract's primary key. `failed_checks` is a JSON array of sentences,
  on the cell it concerns in the long layout. A `pdf_table` snapshot keeps its index page as a fetch. A listing
  crawl's checkpoint is tied to how its items were read, a finished year rechecks its listing's total once a run,
  a moving total restarts the listing walk instead of stopping the crawl for good, a gone item is named and asked
  for again without walking the listing, and one year that can't finish no longer holds the others back. A fetch
  sends exactly the URL the scope check approved, and every redirect stays on the source's own hosts. Valid HTML
  that leaves out optional end tags is read as a browser reads it.
- New source, draft (contract not yet reviewed): `cdc_nrevss_positivity`, CDC's weekly national percent of laboratory
  tests
  positive for COVID-19, influenza and RSV (NREVSS, data.cdc.gov seuz-s2cv), on the existing Socrata adapter. One
  figure for the whole country each week; a question about a state or region is told so.
- SchoolVaxView kindergarten coverage and exemptions (`cdc_schoolvaxview_kindergarten`, CDC data.cdc.gov
  ijqb-a7ye): the percent of kindergartners vaccinated, or with an exemption, by vaccine and dose or exemption
  type, state and school year, as each state reported it, read as published and never added up. Draft contract.
  CDC publishes no confidence intervals here. NA, NReq and the undefined NR and Nreq are no value, never zero, and
  the published text is kept beside the number.
- The Trusted gate (`.github/workflows/trusted-gate.yml`, `python -m health_data_registry.ratchet`, `make
  ratchet`): a check a pull request cannot edit, run from main's copy on `pull_request_target` with a read-only
  token, reading the pull request as data only (a required check once the `main` ruleset lists it, #138). It fails
  a change that lowers a coverage, mutation or other floor, adds a skip, pragma, type-ignore, noqa or lint
  relaxation not in `.github/ratchet-allowlist.txt`, adds a settings file beside `pyproject.toml`, a symbolic link
  or a submodule, drops tests, removes or loosens a required check, touches `eval/sealed/`, adds a way around the
  git hooks or removes a hook, loosens `ci/budgets.yml` (a new key included), or weakens a job that runs mutation
  tests (PR shards, the nightly run, the release gate's mutation check).
- A `pre-push` hook (`scripts/pre_push_gate.py`, installed by `make hooks`): a push to a pull request branch (any
  branch but `pre-pr/**`, `wip/**`, `dependabot/**` and `main`) is refused unless that exact commit already
  passed CI on a `pre-pr/` branch, and a push to `pre-pr/**` first runs ruff, mypy and the changed modules' tests.
  Create a PR branch at the green commit (`git push origin <sha>:refs/heads/<branch>`), and merge main locally
  instead of using GitHub's "Update branch".
- `serve --http`: the hosted, read-only connector over stateless Streamable HTTP (hub releases and live reads
  only), with one deadline per tool call, a result-size cap, rate limits per MCP session and overall, and no
  request content in any log; `space/` for a Hugging Face Docker Space and `docs/dev/hosting.md`.
- Long answers come in pages instead of being refused: every row-returning tool (and the matching CLI commands,
  `get-series`, `get-aligned-with-gbd`, `get-provenance`, `query-sql` and the analysis tools) takes `page` and
  `pin`; each page carries real rows, the same provenance line as every answer, and the exact call for the next
  page, and a pin keeps every page on one version of the data. `query_sql` adds `ORDER BY ALL` when a query has
  no `ORDER BY`. The hosted server refuses to start with a limit of 0, a negative number, inf or nan, or with
  `HDR_PAGE_CHARS` above `HDR_MAX_RESULT_CHARS`.
- Hosted server hardening from review: request bodies over 1 MiB are refused with 413; session ids and pins are
  signed (`HDR_SIGNING_KEY`), calls without a signed session id share one rate-limit bucket, and a refused call
  spends no token; pins carry the answer's row count and row-key hash and may name only release tags; hub
  downloads end by the call deadline and a stuck call never holds the engine past it; `serve --http` binds to
  127.0.0.1 by default with Host and Origin checks; `query_sql` adds tie-breakers to its own `ORDER BY`.
- Hosted query isolation (#64, #74 item 1): every query runs in a child process with an OS memory limit
  (`HDR_QUERY_MEMORY_MB`), a hard kill at the deadline and a capped JSON reply (`HDR_QUERY_RESULT_MB`), so a
  long `lpad` or `repeat` call is stopped and can't exhaust the server's memory. Anything that outlives its call
  poisons the engine until it ends: new calls get a plain BUSY refusal, `/healthz` answers 503 with the cause and
  since when, and after `HDR_POISONED_EXIT_S` (900 s) the server exits so it can be started afresh. Each child
  gets only the tables its query reads and none of the server's environment, and `/healthz` reports whether the
  memory limit was measured to hold. No page of an answer goes over `HDR_PAGE_CHARS`: pages are measured and
  re-cut, and a single row too long for any page, even in a one-row answer, is refused in plain words.
- Condition vocabulary: each catalog entry lists the publisher's own condition labels (`conditions:`, with
  where they come from), and `get_series`, `get_rate` and `get_trend` accept any of them through the semantic
  model's `generic_series`, with the same aggregation rules as the named series. `validate` fails when a local
  snapshot holds a label the catalog doesn't list.
- `describe_dataset` returns `dimension_values` (the values each filter takes) and `presentation_rules`;
  discovery results (`list_sources`, `search_datasets`, `suggest_datasets`, `describe_dataset`) carry each
  source's provenance (source URL, retrieved_at, raw sha256, version, licence, citation, contract status).
- Structured declines: every refusal carries `next_step`, and where they apply `did_you_mean`,
  `nearest_served` (e.g. the state for a county), `served_elsewhere` (the publisher's page),
  `outside_registry` (a GBD cause by name only) or, for `filter_matched_nothing`, the values that exist.
- The server's instructions are an intent-to-tool routing block.
- Repository scaffolding under the Apache License 2.0, with a NOTICE for material adapted from the author's
  earlier MIT-licensed work.
- SECURITY.md (private reporting through GitHub advisories, 14-day first response), CONTRIBUTING.md,
  CODE_OF_CONDUCT.md (Contributor Covenant 2.1), CITATION.cff, CODEOWNERS, pull request and issue templates
  (bug, dataset request, wrong number).
- `licenses/README.md`: what may be mirrored for each class of source.
- CI on every pull request and push to `main`: ruff, mypy, pytest with coverage on Python 3.12 and 3.13.
- CodeQL (Python and Actions), OpenSSF Scorecard, and Dependabot for uv and
  GitHub Actions. Every action is pinned to a commit SHA.
- Release workflow: sdist and wheel, CycloneDX SBOM, Sigstore signatures, SLSA provenance, and PyPI trusted
  publishing.
- Weekly refresh workflow that runs every source's contract check and opens an issue on failure. Publishing
  snapshots to Hugging Face stays off until the maintainer configures it.
- Makefile and pre-commit hooks.
- GitHub Actions pipelines (docs/dev/automation.md): the weekly refresh fetches each public source in its own job
  and publishes and tags `release-<date>` only when every source passes, otherwise it opens an issue; the CROI
  and DOI conference crawls and the Space deploy (release tags on main that passed CI only) wait, with a notice,
  for the code they run; a weekly drift check keeps the scheduled workflows enabled.
- `health-data-registry sitemaps snapshot` and a weekly workflow: copies of the michigan.gov and kentcountymi.gov
  sitemaps, with week-to-week diffs, in a private Hugging Face dataset; a refusal opens a "Sitemap refresh
  blocked" issue and is never worked around.
- `naming.py`: every Hugging Face repository name built from one convention (docs/dev/naming.md), and
  `assert-private`, run before every upload to a private or ops dataset. `HDR_HF_OWNER` owns the public dataset
  and the Space; `HDR_PRIVATE_HF_OWNER` the private and ops datasets.
- ADR 0013: the browser fetcher may read government hosts with an honest user agent, at least 10 s apart and with
  no evasion; a challenge page, CAPTCHA, 401, 403 or 429 stops the crawl and is recorded as blocked.
- Catalog entries carry `hosting: public` or `hosting: private` (the default). Only `hosting: public` sources
  are refreshed for and published to the open data release, and the pre-publish check refuses data files staged
  for any other source. It also refuses a snapshot with no rows, or a data file whose row count differs from
  its snapshot's manifest.
- The MCP server and its read-only tools: `list_sources`, `search_datasets`, `describe_dataset`,
  `suggest_datasets`, `get_series`, `get_aligned_with_gbd`, `get_provenance`, `list_caveats`, `find_prior_work`
  (says the index isn't built yet), `get_publication_outlook` and the guarded `query_sql`.
- Analysis tools with 95% intervals, each row labelled as computed: `get_rate`, `compare_rates`, `get_trend`,
  `age_adjust` and `check_signal`.
- The first catalogued sources: CDC NNDSS weekly, NHSN antimicrobial resistance, RESP-NET, HAICViz C. difficile,
  Census county population and WHO tuberculosis incidence (the entries below add the rest; `list_sources` lists
  them all); every contract is a draft.
- WHO data read live from WHO per question, held in memory only, never stored or published.
- The open data hub read path: CDC and Census answers come from the hub's dated releases, checked against their
  sha256; when the hub has no release yet, a plain message says so.
- The hosted server, a Claude custom connector with no sign-in: https://jtouley-health-data-registry-mcp.hf.space/mcp.
- Clinician helpers as MCP prompts, Claude Code skills, a Claude plugin with its marketplace, and a Claude
  Projects kit; an npm launcher and a Claude Desktop extension (`.mcpb`).
- Provenance on every result: source address, fetch time, raw-file sha256, version, contract review status,
  licence and citation.
- Four more CDC Active Bacterial Core surveillance (ABCs) tables, each a draft source and its mart on the pattern
  of `cdc_abcs_pneumococcal`: `cdc_abcs_group_a_strep` (data.cdc.gov 9y49-tura), `cdc_abcs_group_b_strep`
  (95m5-agj4), `cdc_abcs_haemophilus_influenzae` (uxwq-vny5) and `cdc_abcs_meningococcal` (8bda-nhxv), 1997 onward.
  Case and death rates by age, race and sex, rates by emm type, serotype or serogroup, counts, syndromes and, for
  the streptococci, antibiotic resistance. Every published cell is kept with its total-row flag and is never added.
  Rows CDC labels Percent are shown as sent, between 0 and 1. Every count row says it isn't stated whether it is
  for the surveillance areas or CDC's estimate for the United States (#683). Each row names the pooled surveillance
  areas, says CDC gives no interval, and carries CDC's 2010 note on missing data.
- Source `ahead_ehe_indicators`: AHEAD's six Ending the HIV Epidemic indicators (new diagnoses, estimated
  incidence, knowledge of status, linkage to care, viral suppression and PrEP coverage) for every state, DC and
  Puerto Rico from 2017, read from the "State totals" sheet of AHEAD's "Download All Data" workbook on
  ahead-files.hiv.gov through the generic `https_file` type (config only). Every published figure comes with its
  denominator, its 95% interval and relative standard error where AHEAD gives them, and AHEAD's notes as caveats:
  2025 and 2026 preliminary, empty cells never zero, and CDC's advice not to cite specific PrEP coverage points.
  These are the EHE initiative's monitoring indicators from CDC's surveillance, not clinic or Ryan White data.
  AHEAD declares CC0, but its PrEP numerators come from IQVIA pharmacy data whose reuse terms aren't
  confirmed, so the source is read live from AHEAD for each answer and never stored or published until the
  maintainer decides. A completeness rule catches a change in the length of
  AHEAD's notes under the data. Fact model `fct_ahead_ehe_indicators`, dbt unit tests, synthetic fixtures and a
  network check. Contract 0.1.0, draft.
- New source, draft (contract not yet reviewed): `cdc_haicviz_candidemia`, CDC's Emerging Infections Program
  candidemia surveillance (HAICViz - Candidemia, data.cdc.gov 34p9-h4us), 2009-2019: incidence per 100,000 for all
  EIP sites together, by age group, sex, race and site, plus deaths, Candida species and antifungal resistance as
  published. Only incidence is a series: CDC states no unit for the other figures, so they are shown as published
  with that open question. Every answer names the EIP sites, never a state or the United States. The table has no
  C. auris, which CDC covers separately; C. auris questions still go to the notifiable-disease tables.
- Each row of the TB-by-reporting-area and NNDSS weekly and yearly facts now says what kind of place it is
  (`place_level`: nation, census division, state, part of a state, city, territory, and so on), read only from
  the publisher's own table: CDC's United States row, its footnote 1 list of territories and freely associated
  states, the partial-place notes, and, for NNDSS, the heading row CDC prints each state or territory under (a new
  `printedUnder` declaration on the source contract, with a warning when its row order stops being 11 digits).
  A row whose kind can't be read keeps its row and says why. Every fact that declares a place level gets a build
  warning when one place key is read at two levels, or at a level on some rows and none on others. The data tools
  don't read `place_level` yet, so a comparison through them doesn't check it (#462).
- The `metastore_url` extension (hook `resolve`, ADR 0016) for `https_file`: for a publisher that serves a dataset
  by a stable id while its file's link changes each release, the catalog's `api_url` is the dataset's metadata
  record, and the file read is the one download link it names for the declared dataset id, media type and file name
  (each matched exactly). The metadata is fetched by the core and kept in the raw store; metadata past `max_bytes`
  is refused once read (the download itself is under the fetcher's usual cap). The link, and every redirect from
  it, must be on the entry's own hosts and match one of its `scope_paths` whole, checked before each request. A
  resolver without `scope_paths`, beside a declared request (ADR 0021) or on a json source is refused when the
  catalog loads. The manifest, stored or live, names the metadata (`resolved_from`, its sha256) after the file the
  rows came from.
- Source `nchs_covid_deaths_age_state`: NCHS's Provisional COVID-19 Deaths by Sex and Age (data.cdc.gov 9bhg-hcku),
  which NCHS stopped updating on 27 September 2023. Deaths involving COVID-19, pneumonia and influenza, and deaths
  from all causes, by state, sex and age group, by month and year from January 2020 to 23 September 2023. Every
  row is kept, NCHS's wider age groups included, and the fact says what each age group is (all ages, one of the
  eleven standard groups, one of NCHS's five wider groups that overlap them, or a label to review). The all-ages
  yearly rows feed get_rate as crude death rates; the age series read the eleven standard groups, so age_adjust
  standardises to the 2000 US population once a population by age group is loaded (#622; until then it says so).
  2023 says it stops at 23 September, age_adjust's answer included. Counts from 1 to 9 stay empty with NCHS's note,
  never zero, and a table NCHS no longer updates never says its figures "may change". Warn rules check that the
  eleven standard groups add up to All Ages, Female plus Male to All Sexes, and the 52 jurisdictions to the United
  States, for every cause.
- Catalog entries can declare `discontinued: {date, statement, source}` with the publisher's own words; every
  answer from such a source then says the publisher stopped updating the table and when. Its page must be on the
  source's own catalogued host.
- compare_rates by group refuses in plain words, with a next step, when the condition is published only as counts
  by that group (a dimension its count series declares): a group's rate needs its own population, and a group's
  count is never divided by everyone's. A comparison whose condition two sources publish under the same name says
  to ask again with source_id.
- The first topic data product, STI (and mpox): `contracts/products/sti.odps.yaml` answers "Syphilis, gonorrhea,
  chlamydia: US, Michigan, Detroit?" with two output ports, each a data product view generated from its ODCS
  contract (`make contracts`) over one mart: `sti_nndss_weekly` (the first port: NNDSS weekly rows for chancroid,
  chlamydia, gonorrhea, mpox and primary, secondary and congenital syphilis) and `sti_us_annual` (CDC STI
  Surveillance national counts by year). A view keeps its mart's rows whose condition is one of its declared labels
  (each checked against the catalog), changes nothing and sums nothing, so every flag, meaning, status, total-row
  mark and snapshot passes through, with the source id on every row. Product tests: the view's row count equals
  its mart's filtered count, and its condition holds only the declared labels; dbt unit tests cover the filter.
  The two ports are never added together. The tools don't read views yet (ADR 0020, proposed); Detroit (read live)
  and CDC's state rates (#376) join later.
- ADR 0022 (accepted 12 Dec 2026): how current each number is. Contracts declare the publisher's update cadence,
  usual delay, first period, which periods are final or provisional, and its own cutoff dates, each from the
  publisher's words; each load records the latest period it holds. Answers don't volunteer any of this:
  `describe_dataset` and `get_provenance` show it, and Claude answers from them when someone asks how current or
  complete the data is. Answers keep the publisher's own provisional marks on rows.
- Source `ahead_ehe_jurisdictions`: AHEAD's six Ending the HIV Epidemic indicators (new diagnoses, estimated
  incidence, knowledge of status, linkage to care, viral suppression and PrEP coverage) for the 48 EHE counties,
  the District of Columbia and San Juan Municipio from 2017, including Wayne County, Michigan. Read from the
  "Jurisdiction totals" sheet of the same AHEAD workbook as `ahead_ehe_indicators`, through the generic
  `https_file` type (config only), and read live from AHEAD for each answer, never stored or published, until the
  maintainer rules on the IQVIA-derived PrEP counts (#633). Each county is the place and its state only says which;
  a county is never added up to its state. PrEP coverage above 100% (New York County, 2021 to 2023) is kept as
  AHEAD published it, with a caveat that its count and its denominator are separate estimates. Fact model
  `fct_ahead_ehe_jurisdictions`, dbt unit tests, a synthetic fixture and a network check. Contract 0.1.0, draft.
- New sources, draft (contracts not yet reviewed): `cdc_arbonet_pow`, `cdc_arbonet_eee`, `cdc_arbonet_lac`,
  `cdc_arbonet_sle` and `cdc_arbonet_jcv`, human Powassan, eastern equine encephalitis, La Crosse, St. Louis
  encephalitis and Jamestown Canyon virus disease cases reported to CDC's ArboNET by state of residence and year
  (probably of illness onset), from 2003, 2004 or 2011 to 2025, for all disease cases and for neuroinvasive
  disease cases. Each is the CSV behind the state map of CDC's historic data page for that disease, read as config
  on the `https_file` type, the same layout as `cdc_arbonet_wnv`. Neuroinvasive disease is its own series; CDC's
  cumulative rows are flagged as total rows. Marts `fct_cdc_arbonet_pow`, `_eee`, `_lac`, `_sle` and `_jcv`,
  generated from their model contracts.
- New source `cdc_covid_variants`: CDC's SARS-CoV-2 variant proportions (data.cdc.gov `jr58-6ysp`), the share of
  sequenced specimens each variant makes up, for the United States and HHS regions 1 to 10 (asked for as Region 1 to
  Region 10), with CDC's 95% intervals and reliability flags, from every CDC release since May 2021. Unweighted
  empiric 4-week estimates (CDC's current method), weighted 2-week and 1-week estimates (to June 2025 and May 2023)
  and Nowcast projections are separate series, never mixed, and answer only a question about variants, lineages or sequencing. Draft
  contract, semantic model, generated staging and intermediate models, and the fact `fct_cdc_covid_variants` on the
  MMWR calendar.
- A semantic metric may name the dimension holding a publisher's release (`newest_release`), for a table that
  publishes every earlier period again in each release: a series then reads each period from the newest release
  of its cell (every other dimension's value, over the whole table) and says which release that is; asking for one
  release, or grouping by release, reads it as it is. `newest_release_across` names dimensions the newest release is
  chosen across (CDC's variants, whose list changes between releases), so a variant a newer release no longer lists
  is never read from an older one. The release column must be a required date, timestamp or integer, and get_trend,
  compare_rates and get_rate say that periods may come from different releases.
- get_series reads a source whose only series are generic ones (`generic_series`) when asked for it by
  `source_id`, instead of saying it has no series.
- New source, draft (contract not yet reviewed): `cdc_fluview_ilinet`, CDC's outpatient influenza-like illness
  surveillance (ILINet) as FluView Interactive downloads it: each MMWR week's percent of outpatient visits for
  influenza-like illness (weighted by state population, and unweighted), visits for ILI in all and by age group,
  providers reporting and all visits, for the nation and HHS regions from 1997-98 and 55 states and jurisdictions from
  2010-11. The first source read by a declared POST (ADR 0021): three fixed bodies on `https_file`, one per place
  type, each asking for FluView's seasons 1997-98 to 2026-27; a new season is a reviewed catalog change. CDC's X is
  kept beside the empty number wherever it stands in place of one, never a zero, and what X means is an open
  question in the contract, as are empty cells. Caveats quote CDC that the percent's magnitude is not appropriate to
  compare between regions and seasons, and the 2021-22 change to the case definition. CDC gives a week only as its
  MMWR year and week number, so the staging extension `mmwr_week_ending` (#636) adds the Saturday that ends it by CDC's
  MMWR week rule beside the published values; get_series, get_trend and check_signal then read the weekly percent
  (by state or HHS region the unweighted percent; asked without a place, CDC's weighted percent for the United States
  as a whole, which asking for the United States by name doesn't reach yet). The national and HHS region rows are
  declared total rows, so a sum over the table never counts the same visits twice. Rules hold back a load that lost
  its state or HHS region rows or its by-place percent, and warn on every answer once the newest week is more than
  three weeks older than the load (the declared seasons end with 2026-27). The mart `fct_cdc_fluview_ilinet`,
  generated from its model contract, also carries each week's dates from the MMWR calendar and names the national
  row the United States beside CDC's X. ILI activity levels and census divisions are not fetched.
- Two sources from CMS's Provider Data Catalog (Care Compare), read through the `metastore_url` resolver:
  `cms_hai_state` (Healthcare Associated Infections - State, `k2ze-bqvw`) and `cms_hai_national` (`yd3s-jyhd`).
  Each state's standardized infection ratio (observed / predicted infections) for CLABSI, CAUTI, SSI after colon
  surgery and abdominal hysterectomy, MRSA bacteremia and C. difficile, with CMS's lower and upper confidence limits
  (published as rows of their own and returned beside the SIR), CMS's footnotes with their meanings, and the
  12-month reporting period; plus CMS's national values (1 for every measure, kept with an open question on what
  that is). Draft contracts 0.1.0, semantic models, generated staging, intermediate and facts
  (`fct_cms_hai_state`, `fct_cms_hai_national`). Series answer only questions about SIRs, predicted infections,
  hospitals or CMS, so a plain C. difficile or MRSA question still goes to the case-based sources. The hospital-level
  file is refused by the row guard (it publishes each hospital's address and telephone): issue #556.
- `get_series` finds a gated series by a declared alias of its condition beside one of its words ("C. difficile
  SIR" for CMS's "Clostridium Difficile (C.Diff)" SIR series), as it already did by the condition's own label.
- A contract can declare how the publisher writes a date (`customProperties.dateFormat`, a strptime layout such as
  CMS's `%m/%d/%Y`): staging reads it as a date and the raw layer keeps the text as sent. A semantic time dimension
  can declare grain `period_end` (a reporting period named by its last day, read as the year it ends in), and a
  series can declare `limit_of` (a confidence limit the publisher writes as a row of its own): `get_series` and
  `get_rate` return it beside its figure, while `compare_rates`, `get_trend` and `check_signal` leave it out.
- A model contract's `derivedBy` cases can declare `otherwiseWarns: true` when its `otherwise` is a fallback the
  publisher's labels should never reach. The generated mart then gets a warning test (`<model>_<column>_never_otherwise`)
  that no row takes it, so a new label shows up instead of passing the declared-values test. The row is kept, with its
  fallback. Every case and the `otherwise` must then be literal text, and no case may give the `otherwise`'s text.
  `fct_cms_hai_state` and `fct_cms_hai_national` (model contracts 0.2.0) declare it on `statistic`, whose
  fallback "not stated" would catch a Measure ID with a suffix other than SIR, CILOWER or CIUPPER (#643).
- The enteric and foodborne data product, `contracts/products/enteric_foodborne.odps.yaml` ("Salmonella,
  STEC, Shigella trends and outbreaks?"), with its first output port `enteric_nndss_weekly`: a data product
  view of the NNDSS weekly mart that keeps the rows of 20 labels for FoodNet's pathogens and the other
  enteric and foodborne conditions NNDSS reports (without hepatitis A), each checked against the catalog.
  Every column passes through unchanged, so each count keeps CDC's flag, its meaning and its status;
  nothing is summed, and the contract says that post-diarrheal HUS and STEC may count the same patients.
  NORS outbreaks and BEAM isolates are later ports, never added to case counts. No tool reads views yet
  (ADR 0020, proposed).
- `find_prior_work` answers from the conference abstract index instead of refusing "index not built" (#106). It
  searches IDWeek, SHEA Spring, APIC and ICID abstracts by condition, topic or tag, the data set used (e.g. GBD),
  place, conference and years, and returns title, conference, year, DOI link, our word-rule tags and each record's
  provenance. `count_by` counts them by conference, year or tag. Abstract text is returned only for CC BY or CC0
  abstracts, only when asked, with their authors, journal and licence. A conference or year the index doesn't hold is refused or noted in plain words
  with what it does hold, and is never counted as zero. Each source is read from its own private store, locally or
  on the hosted server, with a plain refusal naming the conference's page when the store can't be reached.
- A `record_count` measure kind and an `abstract_count` metric in each abstract source's semantic model, counting
  abstracts by DOI by conference, year or tag set.
- FoodNet hospitalizations (#604): for each of the nine FoodNet pathogens, the number of patients hospitalized
  among the laboratory-diagnosed infections, all FoodNet sites together, 1996-2024, as CDC published it, beside the
  infections, incidence and deaths. A question needs a hospitalization word ("Campylobacter hospitalizations"), and
  every answer names the FoodNet surveillance sites, never a state or the United States. Site rows still answer
  through `query_sql` and the mart only, each named as that site's catchment, until place keys for a surveillance
  catchment land (#223, then #680). `get_aligned_with_gbd` names the GBD cause for these rows but suggests no GBD
  call: a count of hospitalized patients is not GBD incidence. Contract 0.2.0 (the hospitalized column's meaning is
  now declared, with new checks that hospitalizations and deaths are never negative or above the infections),
  semantic model 0.2.0.
- The HAI and AMR data product: `contracts/products/hai_amr.odps.yaml` answers "How common are C. diff, resistant
  organisms and C. auris?" with four generated data product views, each over one mart: `nhsn_percent_resistant`
  (the first port: NHSN percent resistant with CDC's 95% interval), `cdi_eip_annual` (EIP C. difficile cases and
  rates), `cauris_arln_resistance` (AR Lab Network antifungal testing of C. auris isolates) and
  `cauris_nndss_weekly` (NNDSS C. auris clinical and screening cases, each its own series). The four C. auris counts
  are never added; MuGSI and iSA join once their marts are generated.
- A series measure for counts of hospitalized patients (#699): `get_series(measure="hospitalized")`, and the rate,
  comparison and trend tools read it as they read deaths. Its rate is said to be a rate of hospitalized patients,
  never a case rate or an admission rate, and `get_aligned_with_gbd` suggests no GBD call for it and says why: GBD
  publishes no hospitalization measure. Questions using "hospitalized", "hospitalization" or "inpatient" ask for it;
  "admissions" does not, since a count of admissions is not a count of hospitalized patients.
- `mdhhs_sti_county`: MDHHS's chlamydia, gonorrhea, primary and secondary syphilis and all-syphilis cases and rates
  per 100,000, by sex, for Michigan and each of its 83 counties, 2001-2024 (#549). michigan.gov's terms forbid
  copying, so it is read live for each question, 10 s a page, never stored, with the terms on every answer. A
  question reads only its places' pages, with Michigan's beside a county's: "Wayne County, Michigan" is four pages,
  about 40 s (#593). A question needing more pages than one answer allows (more than five counties) is refused in
  plain words before any request, with a next step. MDHHS's own marks stay as printed: a dash is its zero, an
  asterisk a figure it withholds, and neither becomes a number. Michigan's
  rows are MDHHS's own, never summed from counties. Questions about other states or the whole country don't read
  it.
- html_table reads text printed once on a page (`page_fields`, e.g. the heading that names the place), and
  wide_to_long names a bare year column's values (`value_names`) and cuts a rate from its printed margin
  (`split`); both are declared in the catalog and change nothing for sources that don't set them.
- One-click install: the first step of "Start in Claude" in the README and of the setup guide is a link that opens
  Claude's Add custom connector window with the name and the hosted address filled in, plus a link for a Team or
  Enterprise owner to add it for the whole organisation. Pasting the address by hand stays as the next step.
  `make docs` writes both links from `HDR_PUBLIC_URL`.
- Every tool has a plain-words title (for example "Get a rate per 100,000"), as Claude's Connectors Directory
  requires.
- `docs/dev/directory-submission.md`: the maintainer's checklist for submitting the hosted server to Claude's
  Connectors Directory.
- The US notifiable diseases data product: `contracts/products/us_notifiable_diseases.odps.yaml` answers "Cases of a
  reportable disease this week and year, by state?" with two generated data product views: `nndss_weekly_cases`
  (the first port: every row of the NNDSS weekly fact) and `nndss_annual_cases` (each label's year read at its last
  week with a number, labelled year-end, running total, incomplete or not published). The two are never added. CDC's finalized annual tables
  join when #374 merges.
- The vaccine-preventable diseases data product, `contracts/products/vaccine_preventable.odps.yaml` ("Is
  measles or pertussis rising, and what is coverage?"), with its first output port `vpd_nndss_weekly`: a
  data product view of the NNDSS weekly mart that keeps the rows of 25 labels for Haemophilus influenzae
  invasive disease, invasive pneumococcal disease, measles, meningococcal disease, mumps, pertussis, polio,
  rubella and congenital rubella syndrome, tetanus and varicella, each checked against the catalog. Every
  column passes through unchanged, so each count keeps CDC's flag, its meaning and its status; nothing is
  summed. Vaccination coverage is a later port of the same product, never combined with case counts. No tool
  reads views yet (ADR 0020, proposed).
- The vector-borne and zoonotic data product, `contracts/products/vector_borne_zoonotic.odps.yaml` ("West
  Nile, Lyme, ehrlichiosis by place and season?"), with its first output port `lyme_county_cases`: a data
  product view of CDC's Lyme disease county mart for 2022 onward that keeps every row, suppressed and unknown
  counties included with their statuses in words, and names the source on each row. Every column passes
  through unchanged and nothing is summed. The product answers Lyme only for now: ArboNET West Nile cases, the
  NNDSS rows that carry ehrlichiosis and the earlier Lyme eras are already loaded and are later ports, the eras
  never one trend with this one. No tool reads views yet (ADR 0020, proposed).
- A live source whose pages are one place each (html_table `pages` with declared `places`) is read only for the
  places a question names: get_series, get_aligned_with_gbd, get_rate, compare_rates, get_trend, age_adjust and
  check_signal record their places, and a read in memory is reused only when it holds their pages (#593). A later
  page of the same answer, and a call that names no place (get_provenance, query_sql), use the read already held,
  and the read's notes name the places it holds.
- The viral hepatitis data product: `contracts/products/viral_hepatitis.odps.yaml` answers "Acute and chronic
  hepatitis A, B and C, and how many carry it?" with two generated data product views: `us_hepatitis_cases` (the
  first port: CDC HepTracker's reported cases by year and group; its death rows are left out, since a death is not
  a case) and `hepatitis_nndss_weekly` (NNDSS weekly rows for sixteen hepatitis labels, each its own series). No
  source on main yet says how many people carry hepatitis B or C; Detroit's hepatitis C joins once the live read
  runs views (#589).
- Mart `fct_arbonet_state_annual`: every row of the six ArboNET facts (West Nile, Powassan, eastern equine
  encephalitis, La Crosse, St. Louis encephalitis and Jamestown Canyon virus disease) side by side, each with the
  source it came from, and what kind of place each state is (`place_level`: state for the 50 states and DC,
  territory for Puerto Rico, not stated for any other code, the postal code compared as CDC writes it), declared
  once for all six in the mart contract's `derivedBy`, whose labels are tested and whose `not stated` warns (#667).
- Source `census_state_pop_age`: the Census Bureau's Vintage 2025 resident population of each state on July 1,
  2020-2025, by single year of age, sex, race and Hispanic origin (SC-EST2025-ALLDATA6 on www2.census.gov, no key),
  a denominator only (hard rule 11). It serves the population of a state and of the nation in the 2000 US standard
  population's 11 age groups, so `age_adjust` now finds a population by age group for any source of case or death
  counts in those groups. The resident population was chosen over the civilian one because it reproduced NCHS's
  published death rates (59 of 59 cells for January 2021 within rounding on Vintage 2021, against 54 of 59 for the
  civilian population; issue 622). With it come `valueBands`, a contract property that groups a whole-number column
  (single years of age) into named groups without changing a stored value, the mart `dim_census_state_pop_age`, and
  a row-guard fix: a column whose whole name is a population estimate (POPESTIMATE, Population) counts as a count
  of people only when it holds numbers, so "Population Type" or a text "Population" column in a line list never
  passes as one. valueBands groups must be contiguous; a value in no group is labelled "not in a declared group",
  a filter on a banded column takes only its group labels, and a running total refuses a banded column.
- `age_adjust` also gives each age group's crude rate with an exact Poisson 95% interval, and the crude rate's
  interval for all ages, beside the age-adjusted rate. Where no population by age is loaded for the place or year,
  it says so (`no_population_by_age`) rather than that the age groups don't match.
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
- The tuberculosis data product: `contracts/products/tuberculosis.odps.yaml` answers "TB cases and rates, US to
  Detroit, and abroad?" with two generated data product views: `tb_nndss_weekly` (the first port: NNDSS weekly
  provisional TB cases) and `tb_us_reporting_areas` (CDC's verified annual TB cases and incidence rates by
  reporting area, 2023 and 2024). The two are never added. Detroit and WHO's estimates abroad (read live, never
  stored) join once the live read runs views (#589).
- `compare_rates` on two published figures with intervals adds whether the two 95% intervals overlap, labelled
  "not a significance test" (overlapping intervals can still hide a significant difference; the difference's own
  interval says that). Lyme disease gains an age-group series in each of its three tables (semantic models
  0.2.0). A count with no Census estimate for its year says which years the loaded estimates cover (from 2020 for
  the current Census table), and every computed rate row names its denominator (count / Census July 1
  population).
- NIS-Teen vaccination coverage (`cdc_nis_teen_coverage`, CDC data.cdc.gov ee48-w5t6): estimated percent of
  teens 13-17 vaccinated, by vaccine and dose, place (US, HHS region, state, selected local areas), survey year and
  population group, read as published and never added up. Draft contract. CDC's 95% interval is kept as the text
  CDC publishes ('60.3 to 68.3') and returned by `query_sql`; `get_series` shows it once a staging extension
  splits it into two numbers (#172). Ask by vaccine ("Tdap vaccination", "HPV vaccination", "MMR"): a question
  that names only the disease ("tetanus", "varicella") gets case counts, never a coverage percent.
- New sources, draft (contracts not yet reviewed): `cdc_tb_age_group` and `cdc_tb_race_ethnicity`, CDC's verified
  TB disease cases, percentages and incidence rates per 100,000 in the United States (the 50 states and DC) by age
  group and by race and ethnicity, 1993 to 2024, from the data tables of Reported Tuberculosis in the United States,
  2024, read as config on the `html_table` type. CDC's labels, footnote markers and its '--' (data not available)
  are kept as printed, never read as zero, and rates are CDC's own. The all-ages count answers a plain TB question
  for 1993 to 2024; get_series' `age_group` argument reads CDC's age-group counts ("TB in people 65 and older"); a
  question that names age ("TB rate by age") or race or ethnicity ("TB by race") gets each group's figures side by
  side. Race and ethnicity is not yet a `get_series` argument: that waits on its own change.
- The `column_groups` staging extension: a table that prints one block of columns per group (age group or race over
  'No.', '(%)' and 'Rate') becomes one row per group, every printed column named in the catalog, and a value the
  table prints no column for left empty. An extra or renamed group stops the load.
- COVID-19 variant proportions: the fact table `fct_cdc_covid_variants` marks each row from the newest release for
  its place, period and kind of estimate (`is_newest_release_for_period`), whichever variants that release lists, as
  get_series and the other series tools read it. No row is removed: earlier releases' figures stay in the table
  (#607).
- `mdhhs_sti_county` is kept in its own private store, by the maintainer's decision of 11 Dec 2026 (#549):
  michigan.gov's terms forbid copying, and the maintainer, told so, decided to keep a private copy anyway. Never in
  a public release, the public lake or git; the terms are on every answer. `fill-private` and
  `.github/workflows/fill-private.yml` read MDHHS's pages a place at a time, 10 s a page (the catalog's
  `min_interval_s`), at night in US time, storing each place as soon as it is read, and upload the store to the
  source's private dataset. Every tool reads the store, locally or hosted, and runs the source's models over it in
  memory. A place the store doesn't hold yet, or every place when the store can't be reached, is read live for
  that answer only, and the answer says so; with no live read possible, the answer says so in plain words, with
  MDHHS's own page as the next step. Contract 0.2.0.
- `get_series` takes `race_ethnicity` (e.g. "Hispanic"), read like `sex` and `age_group` from the publisher's own
  race and ethnicity rows, under its own labels. A group matches a label only when it is the same words or another
  spelling of the same group listed in the question words: "Black" is never read as "Black, NH", and "Hispanic"
  never as NCHS's narrower "All races, Hispanic, Mexican". NHANES (its race and Hispanic origin estimates) is the
  first source with this breakdown.
- `cdc_atlasplus_hiv_historic`: get_series reads CDC's national HIV figures by race/ethnicity from CDC's own rows,
  under CDC's own labels, with CDC's note that each race group is non-Hispanic beside every row. Each CDC label is
  read as the non-Hispanic group it is: "non-Hispanic White", "non-Hispanic Black" or CDC's own
  "Black/African American" read CDC's rows, while "White", "Asian", "AI/AN" or "Black" of any origin read none and
  the answer lists CDC's groups. "Hispanic" reads CDC's Hispanic/Latino (any race).
- Semantic models: a breakdown may declare `label_groups`, the group each publisher label is (from the publisher's
  codebook), so a label that would read as a wider group is matched only by its own group's words.
  `_question_words.yaml` 0.6.0 adds White, Asian and Multiracial of any origin and non-Hispanic Multiracial.
- New source, draft (contract not yet reviewed): `cdc_atlasplus_hiv_historic`, CDC's AtlasPlus Historical Data
  Extract: national HIV surveillance and Medical Monitoring Project indicators, 2014-2024, by gender identity, age
  group, race/ethnicity and transmission category, the records CDC removed from AtlasPlus after January 20, 2025.
  CDC no longer updates the file, so the catalog marks it discontinued and pins its sha256. CDC's column 'Sex'
  holds gender identity in this file (Man, Woman, Transgender woman, Transgender man, Additional gender identity),
  and every answer by sex says so. Counts and CDC's own rates, percentages and scores are read as published;
  'Data not available' is kept beside every empty figure; overlapping age groups and all-groups rows are never
  added. Mart `fct_cdc_atlasplus_hiv_historic`, generated from its model contract, says per row whether CDC's
  figure is a rate per 100,000, a percentage or a median score.
- `get_series(sex="transgender women")` (and "transgender men") reads a publisher's own transgender woman or
  transgender man category.
- NIS-Child vaccination coverage (`cdc_nis_child_coverage`, CDC data.cdc.gov fhky-rtsk): estimated percent of
  young children vaccinated by a given age (e.g. by 24 months), by vaccine and dose, place (US, HHS region, state,
  selected local areas) and birth year or birth cohort, read as published and never added up. Draft contract.
  `get_series` reads single birth years only (the two- and four-year cohorts overlap them and stay in `query_sql`),
  and each series' age and dose are draft choices pending a maintainer's review.
  CDC's 95% interval is kept as the text CDC publishes ('92.2 to 96.1') and returned by `query_sql`; `get_series`
  shows it once a staging extension splits it into two numbers (#172).
- New source, draft (contract not yet reviewed): `cdc_sti_state_rates`, rates of reported chlamydia, gonorrhea,
  primary and secondary syphilis and congenital syphilis for each state, DC and US territory, 2014-2023, from the
  data files of CDC's final STI Surveillance 2023 report. Congenital syphilis is per 100,000 live births and the
  others per 100,000 population; where CDC published no rate (`NA`) the row is kept with what the code means, never
  as a zero. Mart `fct_cdc_sti_state_rates`, generated from its model contract.
- The `https_file` adapter can read several files of one zip archive that share one header as one table
  (`zip_members`), each file's sha256 kept in the snapshot's manifest.
- End-to-end tests for #763's condition caveats in `get_rate`, `compare_rates` (two places and two years),
  `get_trend`, `age_adjust` and `check_signal`, from counts and from a publisher's own rates (#805). Each answer
  carries its condition's caveats and never another condition's.
- Every tool that takes a condition reads the names physicians use, declared per source with the publisher's own
  page and words (`condition_synonyms` in the semantic models): rubeola is measles (never rubella), German measles
  is rubella, whooping cough is pertussis, valley fever is coccidioidomycosis, Legionnaires' disease reads as
  Legionellosis with a note that CDC's label also counts Pontiac fever, and MRSA, VRE, CRE, CRAB, CDI, C. diff,
  HSV-1 and HSV-2 reach their sources' labels. The older catalogs' `conditions.aliases` (TB, C. auris, COVID-19
  and RSV in wastewater, STEC and the others) move to `condition_synonyms` with the same pages; the aliases the
  newer catalogs declare stay in the catalog and still read as their labels (dim_condition name kind
  `catalog_alias`) until they move too. A misspelt word is never read: the labels its near spellings name come
  back as `did_you_mean`, every one when there are several. Labels CDC used in different years for related
  conditions (CP-CRE and CPO; acute hepatitis B before and after its 2024 case definition; coccidioidomycosis
  before and after 2023) are shown apart with CDC's evidence, never joined (NNDSS contract 0.3.0, a schema change:
  hosted NNDSS answers wait for a release built with it). The words used for matching are config
  (`config/condition_matching.yaml`), and the names, synonyms and label links are dbt models (`dim_condition`,
  `dim_condition_link`) with their own contracts.
- ABCs Neisseria meningitidis declares its serogroup rates (B, C, Y, Other) as named series, each read from its own
  published cell and never added (semantic model 0.4.0), so a question about meningococcal rates by serogroup
  names ABCs's serogroup figures; NNDSS, now named by the same organism, counts cases by serogroup beside it.
- Adapter type `dashboard_export`, flavour `atlasplus` (ADR 0023): reads CDC NCHHSTP AtlasPlus's own data service, a
  declared POST whose body is one text of integer ids (`id_text`, built from integers when the catalog loads; at
  most 256 ids and 2,048 characters per value, 1 to 32 bodies). Each refresh reads AtlasPlus's codebook before and
  after the data and makes no new copy if CDC changed it in between. Rows are kept as sent, by position, suppression
  codes included, beside the codebook's own entries in the same snapshot. A refresh in which no request returned a
  row makes no new copy. No catalog entry uses it yet.
- `source.read_timeout_s`: a source with a declared request may wait longer for an answer than the default, from
  30 seconds up to (not including) the 180 seconds any one attempt may take; a `dashboard_export` source must
  set it. A gateway timeout on a declared
  request is not re-sent, and says in plain words that the source keeps its last copy.
- The hosted server's hourly counters also count, for each catalog dataset a tool call read, roughly how many rows
  it read and roughly how long the answer was. Nothing a clinician asked or was answered is counted, though a
  dataset's name can say which condition or place it covers (`space/PRIVACY.md`). The counts stay on the server.
  `health-data-registry caps-report` lists, from a saved copy of the server's log, how often each tool and dataset
  read 5,000 rows or more or gave a very large answer, so a dataset that needs grouping into fewer rows shows up.
- `https_file` reads a csv or xlsx file whose rows are grouped under headings, such as CDC's HIV tables by sex,
  age and transmission category (`section_rows`, up to three levels, each a catalogued pattern). A heading row is
  not loaded as a record; each row below it keeps the heading's text, as printed, as metadata. A heading no level
  describes refuses the file. A column printed with no label, such as a table's row labels, is kept under a name
  the catalog gives it (`label_column`).
- The `wide_to_long` staging step reads columns named year first (`2021 | No.`, `2021 | Rate`, a year printed
  above each pair of columns) with `key_first`.
- The hosted server now checks, once at start-up, whether its read token can see each private store's hub dataset
  it serves (#812). One line in the start-up log names each source and its state: `visible`, `not_visible` (not
  created yet, or not visible to this token), `not_private`, `disabled`, `token_refused`, `not_reached` or
  `not_configured` (the owner or the token not set, or the owner not a valid name). A store that is `token_refused`
  or `not_private` refuses every question; any other store that isn't visible is read live from the publisher for
  a question that names places, and refuses the rest. The server serves either way: the check only reports, and
  each hub call is cut off at the tool-call deadline. `docs/dev/hosting.md` gives the fix for each state. The line
  names sources and states only, never a token or a question.
- `get_series` answers by age group and by sex from rows already loaded but not reachable before:
  - CDC's ABCs case rates: group A strep and meningococcal by age and sex; group B strep and pneumococcal by age
    only, because CDC publishes no sex view of those tables.
  - HAICViz invasive S. aureus and MuGSI (CRE, CRAB) case rates by age and sex. MuGSI has no race view.
  - The three CDC Lyme disease county tables by sex and by age group (0-19, 20+). A group's count adds only the
    cases CDC records in that group, and every such answer says that cases whose sex or age CDC suppressed or
    doesn't know are in no group.
  - NHSN's percent of HAI isolates resistant by sex and by age group (adults, pediatric), each read from its own
    published cell.
  - NCHS's weekly percent of deaths from COVID-19, influenza and RSV by age group, picked with `age_group`.
- An age group asked as "65+" or "65 years old and older" now matches CDC's "≥65 years old".
- Coverage is declared in the contracts and modelled in dbt (#223, #247). `suggest_datasets` can now say "yes, fits"
  for a place: NNDSS for its reporting areas (each state, DC, New York City, Puerto Rico and the other territories;
  New York State without New York City, said in the answer), Census population for every state and county, and the
  MDHHS measles dashboard for Michigan and its counties. Each declaration cites the publisher's own file or page.
  The EIP and RESP-NET catchments are declared as catchments with their places unknown, so they are never a fit for
  a whole state, and the conference abstract lists cover no place. A source that declares nothing stays "unknown".
- One list of place keys, `dim_place` (the United States, states, territories, counties, the cities reported
  apart from their states, ISO3 countries and WHO regions). The server's place names are read from it, and the
  registry refuses a contract whose coverage or `conformedDimensions` names a key that isn't there, or is
  malformed, when it loads. "The United States" is the nation as each publisher reports it; each source that
  declares it says what its national row includes (NNDSS's US RESIDENTS row leaves the territories to their own
  rows), and `suggest_datasets` names that scope. Puerto Rico and the other territories are their own places,
  related to the United States but never summed into it or taken out of it.
  The other names a place goes by in publishers' labels ("US RESIDENTS") and in questions ("New York State",
  "Washington DC") are declared in `dim_place` too, each with where it is read.
- dbt models: `coverage_declarations` (generated from the contracts), `dim_dataset_coverage` (SCD2 on the
  publisher's timeline, with when we learned each declaration), `fct_dataset_place_year_coverage`,
  `int_observed_places` and the `flag_coverage_mismatch` review queue, with tests that declared intervals don't
  overlap, that every declaration cites its basis, and that every place-year in a source's rows is declared.
- CDC's national STI Surveillance source (`cdc_sti_annual`) now holds CDC's own rates per 100,000 of chlamydia,
  gonorrhea and primary and secondary syphilis for men, for women and in total, 2015 to 2024 (2024 provisional),
  and reported syphilis cases by stage (primary and secondary, early non-primary non-secondary, unknown duration or
  late) among women and among men. Ask `get_series` for "gonorrhea" with `sex="men"`, or "syphilis" with
  `sex="women"`. The figures are read as CDC published them, from five more spreadsheets of the same data-files zip;
  nothing is added across sexes or stages, and CDC's Total rate stays its own figure, never Men plus Women.
- The `https_file` adapter reads several members of one zip as one table (`zip_members`), each row naming the
  member it came from (`member_field`), with each member's path and sha256 in the snapshot's manifest.

### Changed

- The sealed TEST workflow (still started only by hand) fills in any input left blank but `base_commit`: the
  current ciphertext named in `eval/sealed_test.toml`, the commit the run started on, and a wave named by the date
  and short sha. A run with nothing filled in still decrypts TEST and is logged as one use of it.
  `EVAL_TEST_KEY` may hold the whole file `age-keygen` writes as well as its key line, in `sealed-test.yml`,
  `routing.yml` and `eval.sealed_run decrypt`; only the key line reaches age, and the value is never printed.
  `golive_run unseal` still hands age the whole identity it is given.
- The sources read live and never stored (WHO GHO tuberculosis and HIV, the three Detroit dashboards, the MDHHS
  measles map) now have the same staging, intermediate and mart models as a stored source, run in memory on each
  live read (the maintainer's decision of 2 Dec 2026). Answers come from the mart: every row the publisher sent,
  with whether each measure was published and, where it was not, the publisher's code and what it means, which
  rows are aggregates (WHO regions and the globe), and the read's snapshot id and the sha256 of each response on
  every row. Nothing is written to disk. `make transform` builds and tests these models on synthetic rows only.
- No pre-pr step and no push hook (the maintainer's decisions, 9 Dec 2026): main has no merge queue, so a run on
  `pre-pr/<branch>` and the PR's run both ran everything, and every change ran the full CI twice. A change now goes
  straight to its PR branch through the commit hooks, the PR's CI is the gate, and a PR merges only on a green
  "CI result". `scripts/pre_push_gate.py` and its `pre-push` hook are gone; `make hooks` installs the commit hooks
  only, and an older checkout removes its push hook with `uv run pre-commit uninstall -t pre-push`. CI, CodeQL and
  the PR fuzzing no longer run on pushes to `pre-pr/**`, and CI no longer reuses a pre-pr run's verdict
  (`scripts/verdict_reuse.py` is gone: with nothing pushed there, it had nothing to reuse). CI's Changes job drops
  `actions: read`. The branch sweep still archives the leftover `pre-pr/*` branches.
- Nightly mutation tests split `registry.py` into shards of about 90 estimated mutants instead of 50. On main,
  `--list --all` lists 215 shards instead of 227. The reason is the coverage model (#290): merged with main it
  lists 241 shards at 50, past the 240 the headroom check allows, and 223 at 90. Every mutant still runs; only
  the shards are fewer, and each takes about 5 to 9 minutes plus setup.
- CI time is a nightly regression run, never a limit that fails a CI run (the maintainer's decision, 2 Dec 2026).
  The "CI budget" step of "CI result" is gone, so no job or step of a CI run measures time. The nightly
  `.github/workflows/ci-time.yml` (`scripts/ci_time.py`) judges main's newest green CI run against the 20 before
  it and `ci/budgets.yml`, and files a regression in one open "CI time regression" issue labelled `type: ci`.
- The README is rewritten for clinicians: five setup steps that each say what you'll see (the Start here
  helper is the check step), a C. auris in Michigan example checked against CDC with every year provisional and
  CDC's later count beside each, a short GBD and PubMed section, and light and dark images from
  `tools/readme_svg/gen.py`. The setup guide no longer says the hosted preview can't answer CDC questions (the hub
  has published releases since `release-2026-11-24`).
- The Something's wrong helper, the setup guide and `docs/tools.md` now tell "the hub could not be reached" (try
  again) apart from "the hub has no published release yet" (retrying won't help).
- `tools/` is linted and type-checked with the rest of the code, and a test fails if the committed README images
  differ from what the generator draws.
- Seven contracts take answers from the publishers' own documents, each cited with its URL, read date and sha256
  in `evidence` (#319): NHSN AR's codebook answers over https and its confidence bounds are kept as sent; NSSP's
  test count is the percent's denominator; SchoolVaxView's national rows, city rows and empty dose are explained
  for 2023-24, with the nine states that count only kindergartners with every required vaccine; Detroit's ED
  visits are classed by discharge diagnosis from MSSS; WHO TB's bounds are a 95% interval. The near-zero review
  queue's thresholds are recorded as a declaration pending maintainer review, and a test checks they match the
  dbt variables.
- **Older copies wait for the maintainer's decision:** `cdc_nhsn_ar_hai`, `cdc_nssp_lab_positivity` and
  `cdc_schoolvaxview_kindergarten` move to contract 0.1.1. Their local snapshots and hub releases built with 0.1.0
  are not read until the maintainer records a `decide compatibility --class metadata` decision for each, or a
  release is rebuilt. In 0.1.0 the hosted server still serves NHSN antimicrobial resistance unchanged, as one of the
  five sources kept live from the 25 Nov hub release; the other two are not yet live there.
- The changelog is written in fragments: each change adds its own file in `changelog.d/` instead of a line under
  [Unreleased] in `CHANGELOG.md`, so pull requests no longer conflict over the changelog.
  `make changelog VERSION=X.Y.Z` writes a version's section from them when it is cut.
- FoodNet on the hosted server (#604): contract 0.2.0 is a schema change, so from the release tag that carries it,
  hosted answers from `cdc_foodnet_annual` (infections, incidence, deaths and hospitalizations) stop until a hub
  release built with 0.2.0 has passed the go-live eval and the release gate. Local servers are unaffected.
- FoodNet's hospitalization series are now measure `hospitalized` under each pathogen's own condition, as its
  deaths are, so answer rows say `hospitalized`, not `cases`. The repeated GBD keys and the repeated 2024
  Campylobacter footnote are gone. A FoodNet question about incidence, a rate or FoodNet itself now opens the
  hospitalized series beside the infections, incidence and deaths. The 0.2.0 condition names ("Campylobacter
  hospitalizations (FoodNet)") are gone: passed as a condition with no measure, such a name now opens all four
  series of the pathogen, so pass `measure="hospitalized"` to get the hospitalized rows alone. Contract
  `cdc_foodnet_annual` 0.3.0: from the tag that carries it, hosted answers from `cdc_foodnet_annual` stop until a
  hub release built with 0.3.0 has passed the go-live eval and the release gate.
- A live read (WHO GHO and the other sources read per question, in memory) now runs its mart's own dbt tests too,
  as `make transform` runs them: the row count against intermediate, each status column's declared labels, each
  not-null column, and the warnings. A failed one is a plain-words caveat beside the answer; one that could not run
  keeps the source from answering, as a contract rule's does (#474). dbt's raw plugin refuses a live-only source's
  load that is not a synthetic fixture on the read as well as at `pin-build` (#475).
- `mdhhs_measles_county` names michigan.gov's terms as its licence (it said no terms were stated); it stays read
  live and never stored. Contract 0.3.0.
- Answers say a draft source's state in a physician's words: "Not yet reviewed. The project's maintainer hasn't
  checked how this source's figures are read from the publisher's files; the figures themselves are the publisher's
  own." They no longer say "contract" there, which found its way into a physician's write-up.
- An answer from a source still served from an earlier copy names that copy by its date ("the copy published on
  25 Nov 2026") instead of a release tag and two contract version numbers, which hard rule 17 keeps out of replies,
  and says a figure quoted from it may change at the next update. The tag and versions stay in the provenance line.
- The six ArboNET facts (`fct_cdc_arbonet_<x>`, model contracts 0.1.0 to 0.2.0) no longer carry `place_level`; it
  is read once in `fct_arbonet_state_annual`, so the 51-code state list and the Puerto Rico case can't drift apart
  between copies again (#667). No answer changes: nothing in the server read the facts' `place_level`. The six
  source contracts' open questions (0.1.0 to 0.1.1) now name the mart's `place_level`.
- A hand-written mart's schema now carries its contract's conformed dimensions and the tests its `derivedBy`
  labels declare, as a generated mart's does; its SQL must write that `derivedBy` exactly (#754's review).
- The rest of the answer around the draft note no longer says "contract" to a physician. The go-live reason reads
  "… runs of new physicians' questions have passed for how this source's figures are read now". The data-checks row
  reads "No checks written for this source run on these numbers". A column's values come from "this server's record
  of the source". A release passed for an earlier reading is "an earlier way of reading this source". `list_sources`
  and `list_caveats` describe review as whether "the project's maintainer has reviewed how its figures are read".
- A catalog entry can keep a caveat to the condition it is about (`condition_caveats`, keyed by the condition a
  series answers; a key no series answers is refused when the registry loads). `get_series` and
  `get_aligned_with_gbd` carry it beside that condition's figures only. A legionellosis answer from NNDSS weekly no
  longer carries the three C. auris caveats, and a C. auris screening answer no longer carries the caveat about the
  2022 clinical restatement. `list_caveats`, `describe_dataset`, the hub dataset card and the Projects kit's card
  still list every caveat, with each condition's own after the general ones (a changed order on the next card).
- `age_adjust` no longer refuses counts by age group it can't age-adjust (ADR 0018). Whenever no age-adjusted rate
  can be computed from them, it shows each age group's count as published, never added up, and the crude rate for
  all ages beside them, every count over the whole population and not age-adjusted. Its first note says which of
  three reasons applies, with the next step where there is one: no source lists population by age group; none is
  loaded for the place and year (the hub's own reason and next step included); or the age groups don't match the
  2000 US standard population's 11 or 19 groups. The refusals `age_groups_mismatch` and `no_population_by_age`
  are no longer given by `age_adjust`; a suppressed age group and a year with no counts by age are still refused.
- `get_rate`, `compare_rates`, `get_trend`, `age_adjust` and `check_signal` now carry the caveats about the
  condition they answer for, beside its figures, as `get_series` does (#763). A C. auris clinical rate from NNDSS
  weekly now says what CDC does and doesn't say about the 2022 restatement. The general caveats these tools carry
  are unchanged: none for answers from counts, and the first three for answers from a publisher's own rates.
- `list_sources` is one short row per source: its id, title, agency, years, places, how often it updates, when it
  was last fetched, review, live, its address, where its data is served from, its first raw file's sha256 and its
  version. Each licence is named once in the notes, with the address of any terms that forbid a copy.
  `get_provenance` still gives every file and how to cite the source.
- Full lists of a source's caveats now name the condition each condition caveat is about, as "For '<condition>': "
  (#764). This covers `list_caveats`, `describe_dataset`, `query_sql`'s notes, the hub dataset card and the
  Projects kit's card. A caveat filed under two conditions names both and is said once. An answer about one
  condition still carries that condition's caveats as written, without the label.
- COVID-19 variant proportions: a period where CDC's newest release no longer lists a variant on its own (it now
  counts it under its parent or Other) now comes back as a row with no figure that says so, instead of being left
  out of the series (#606). get_rate, compare_rates and get_trend give that row the same reason.
- No row limit stops an answer any more: `get_series`, `query_sql` and the analysis tools return every row the
  question matches, in pages when the answer is long, instead of cutting it at 5,000 rows or refusing it. A `LIMIT`
  written in `query_sql` is kept as written.
- The hosted server's rate limits (per conversation, without a conversation id, overall, and the number of
  rate-limit buckets kept) now come from `control_plane/limits.yaml`, reviewed by the maintainer, instead of from
  code. Each `HDR_RATE_*` variable still overrides one on a single server.
- The hosted server gives calls without a conversation (session) id a rate limit of their own
  (`HDR_RATE_SESSIONLESS`, 30 a minute, which must stay below the overall limit), so those calls alone can't use
  up what conversations share, and tells them so in words that never say "this conversation". The number of
  rate-limit buckets kept is now a setting (`HDR_RATE_KEYS`, 10,000, at least 1,000), and the shared buckets are
  never the ones dropped.
- `list_caveats` with a condition now gives the source's general caveats and those about the condition asked for,
  not those about the source's other conditions (#811). It also matches the condition's weekly and age-group
  series, so no serving source is left out. A legionellosis question no longer lists the C. auris caveats from
  NNDSS weekly. Instead, one row names the other conditions that have caveats and says how to see them all.
- `cdc_tb_race_ethnicity` reads race and ethnicity through `get_series`' `race_ethnicity` argument, the way
  `cdc_tb_age_group` reads age groups: "TB in non-Hispanic Black people" gets CDC's count for that group, named in
  plain words with CDC's footnotes said in words ("non-Hispanic Asian (Pacific Islander persons included
  1993-2002)"). A plain TB question now also gets this table's own printed 'Total cases', never a sum of the groups.
  CDC prints no all-groups rate, so each group's rate is still its own series, returned side by side for a question
  that names race or ethnicity ("TB rate by race"); the per-group count series the breakdown replaces are gone.
  CDC's labels and its '--' (data not available) are kept as printed, never zero.
- The hosted server answers from every source whose licence lets it be republished, not only the five served
  before. A source that hasn't yet passed the registry's automated test questions is answered all the same, with
  one short note saying so. Before, it was refused as "not yet live" (ADR 0024, amending hard rule 17).
- `list_sources` shows `automated_checks` ("passed" or "not passed yet") in place of `live`.
- A question that matches several sources read live from their publishers reads them at the same time (one
  publisher host at a time each, and one browser read at a time), so one slow publisher costs one read's time, not
  the sum of all of them. There is no new limit: each read still runs within the answer's own time, and a source
  that can't be read is reported beside the others' rows.
- Mutation tests are an optional manual run that gates nothing (hard rule 13, the maintainer's decision of 12 Dec
  2026): `.github/workflows/mutation.yml` has no schedule and runs only by hand, `make check` no longer runs
  `make mutate`, and `scripts/mutation_nightly.py` loses its `gate` report.
- Refusals become qualified answers, under hard rule 2, "show everything; qualify, don't decide" (ADR 0018,
  #226). A figure that may mislead is worked out when asked, with a plain-words note citing the contract or
  semantic-model rule behind it and, where there is one, the figure without that problem beside it. Fewer
  answers are refusals; some remain (for example a sum across overlapping places or conditions, a sum over an
  inner query, a trend in rates with no population for a year), and `-` is still never 0.
  - A sum of weekly counts across weeks says that weekly counts undercount the year and gives CDC's
    year-to-date count beside it (`year_to_date_at_last_week` in the metric compiler, with the week it was read
    at and how many places had none; `query_sql` names the column). A sum of running totals across weeks, or
    across places or years, is added up with a note, keeping each part's period status and flags.
  - A sum that meets a count with no number adds the reported values only and says how many had none
    (`suppressed_rows`; `…_values_with_no_number` in `query_sql`), instead of having no total or stopping. A
    population with a gap is named on every rate worked out from it. A `query_sql` that turns an empty value
    into a number itself (`coalesce`) gets a note saying so.
  - A `query_sql` sum that takes in the publisher's total rows keeps them and says so, with the sum without them
    beside it (`…_without_total_rows`), instead of leaving them out.
  - `get_rate`, `compare_rates` and `get_trend` work out a rate from *C. auris* screening counts, labelled
    "screening detections, not incidence" (the NNDSS contract's `notIncidence` and new `notIncidenceLabel`),
    with the clinical cases' rate beside it (the contract's new `incidenceCounterpart`); animal rabies is
    labelled as not a rate of disease in people; a count that covers only part of a place is labelled
    "catchment area only", and so are a rate ratio and difference built on it.
  - When more than one published rate matches a group, each comes back on its own row with a note, and
    `breakdown_…` columns say which row is which. A cumulative rate (RESP-NET) asked for across groups comes back
    one row per group, never added up.
  - `check_signal` adds up the weeks that have a number, names those that don't and, where it can, gives the
    same check on the complete 4-week periods beside it. Its `signal` says when the current total may be too
    low, gives no verdict while a current week isn't in the data yet, and the method says how many historical
    totals it used. With no current week that has a number, it returns the weekly counts held and the question to
    ask next.
  - `compare_rates` with no rate on one side returns what each side holds and the next question, not a refusal.
  - The tool text Claude receives and the docs no longer say "never add them"; they say what a tool's note
    means.
- The STI product's `sti_us_annual` view (and the `fct_cdc_sti_annual` mart under it) changes grain at 0.2.0: it
  was one row per infection and year, and now holds the rows of six spreadsheets, each named by `data_file`, keyed
  by file, infection, year, sex and syphilis stage, with `sti` and `cases` empty on rows whose file has none. Read
  one `data_file` at a time: a plain sum of `cases` over the view would add the stage counts to total syphilis.
- `get_series` for chlamydia or gonorrhea, with no measure given, now also returns CDC's Total rate per 100,000
  beside the reported cases, as its own measure. The count series are unchanged. The rate of primary and secondary
  syphilis, and the syphilis stage counts, answer a question that asks for stages, names the stage or asks for a
  rate; a plain "syphilis" question gets the total syphilis counts and is told they exist.
- The rate tools give a syphilis stage count of women or of men no rate per 100,000 against the whole population,
  and say why.

### Removed

- The hosted server no longer limits how often questions come or how much an answer holds (the maintainer's
  decision of 12 Dec 2026). Gone: the rate limits per conversation, without a conversation id and overall, the
  session ids and buckets they used, the cap on calls waiting for the engine, the 140,000-character result
  backstop, the refusal of one row too long for a page (it now comes whole on a page of its own), the 64 MiB cap
  on a query's reply, the 2,000-character cap on a `suggest_datasets` question, the first-300 cut of a
  dimension's values in `describe_dataset`, and the 5,000-row default in the SQL guard. The `HDR_RATE_*` and
  `HDR_QUERY_RESULT_MB` settings are no longer read. Data-quality checks, the read-only SQL guard, HTTPS-only
  catalogued hosts, licence rules and the per-call deadline stay.

### Fixed

- NHSN antimicrobial resistance could not be loaded. CDC leaves the upper 95% bound empty on its rows at 100%
  resistant (66 of 2,627,313 rows on 2 Dec 2026), and the error-severity rule `interval_filled_where_percent`
  then held back the whole copy, so a fresh lake had no NHSN. CDC's column descriptions and methodology say the
  bounds come only with a calculated percent, never that every calculated percent has both, so the rule is now a
  warning: the copy is written, and answers carry the count as a caveat. A bound column that comes in empty on
  every row with a percent still holds back the copy, through a new error rule,
  `interval_column_not_empty_where_percent`. Contract 0.2.0, a rules change: the raw layer is unchanged, and
  hosted NHSN answers stop until a release rebuilt under 0.2.0 passes the release gate and the go-live runs (hard
  rule 17).
- A stored raw file is never trusted for its name (#269). Whenever a refresh reuses `raw/<sha256>`, streamed
  pages included, the file is hashed again, and one that no longer matches, is a link or is missing is refused in
  plain words with a next step; the private raw area does the same. The build pin and the transform don't re-hash
  raw files yet.
- Abstract questions (#166): the first question in a session no longer takes about a minute: a private or live
  table now loads into memory in a few statements instead of one per row (a 4,000-row conference year: 10 s to
  under half a second). Each caveat line is printed once; a private source's caveats were printed twice. In an
  answer that combines sources, each caveat and licence line now names the source it is about.
- The commit hooks that judge the whole branch (contract versions, CI budgets) can pass a merge of main into a
  branch again. While a merge is being committed, HEAD is still the branch's old tip, so they compared with the old
  fork point and counted main's own contract changes as the branch's; they now compare with the merge base of main
  and the merge being made (HEAD and every MERGE_HEAD, so an octopus merge too), and the contract-versions hook also
  looks for decided contract texts in the history being merged in (`contract_check --also-history`). A
  `git merge --squash` leaves no MERGE_HEAD and is still judged against the old fork point: merge main with
  `git merge`.
- `query_sql` refuses a bare name that is the name of a function that reads files, settings or the catalogue
  (`read_csv`, `glob`, `getenv`, `query`, `unnest`, any `duckdb_*` or `pragma_*`, and the other names on a reviewed,
  fixed list) when the query uses it as a column alias, table alias, window or WITH name, and says to choose another
  name or put it in double quotes. Before, `FROM deaths read_csv('x')` passed as a harmless alias; it read no file,
  but the SQL that ran looked like a file read, and the guard's token-soup property test failed whenever it
  generated that case. Everyday names such as `range`, `summary`, `version`, `ct_scan` and `care_setting` still work.
- `get_series` and `get_aligned_with_gbd` now carry each source's own data-check results: a failed or warning
  check, or a code the contract doesn't list, comes with the rows as a plain-words caveat. Before, only
  `query_sql` answers showed them.
- `get_aligned_with_gbd` now returns the publisher's own uncertainty bounds in `lower` and `upper` beside
  `observed_value`; before, a modelled estimate's bounds (WHO) were dropped.
- `suggest_datasets` marks a source "fits" only when its declared coverage holds the question's place,
  condition and years (#111). A place it can't read, or a source that declares no places or conditions, is
  "unknown", never a fit, and generic words ("cases", "years", "lost") never make a fit. A source's places come
  only from its reviewed contract; until a source declares its places (#223), it is "unknown" for every place. A
  question about years of life lost, DALYs or other GBD-modelled measures is handed to the IHME GBD connector. A
  capitalised word is read as a possible place only where a place goes ("in Lagos"), never a sentence's first word
  or a word such as "Black"; a question that names no condition is told to name one; Census and the abstract lists
  are a plain "no" for a disease question; "TB", "HCV", "HBV", "flu", "MRSA" and "CDI" are read as the conditions
  they stand for; and a hepatitis B source no longer fits a hepatitis C question. A question longer than 2,000
  characters is refused at once.
- `get_series` and `get_aligned_with_gbd` skip a live source only when its declared places leave out every place
  asked for; a source that declares no places is read as before. Each gives one refusal per source, never one per
  series, and a "no rows matched" answer names any source left unread (#111).
- Detroit's annual dashboard loads again: its contract (0.2.0) marks `SUM(Cases) flag` as a field that appears only
  when the dashboard shows a suppressed count, so a clean read no longer refuses the whole source (#111). The MDHHS
  measles Case Map had the same fault on a live read and gets the same fix (contract 0.2.0). `mayBeEmpty` is a
  rules change, so both take a minor bump and a re-pull to a new snapshot; neither is hosted.
- `get_series(source_id=...)` honours the source asked for, or refuses in plain words; it never answers from
  another source's labels (#112). `query_sql` on a private abstract source no longer says other tools can answer;
  it says a search tool is planned and where to browse the abstracts for now (#112, #106).
- `suggest_datasets` routes a literature question (papers, abstracts, prior work, case reports, or a named
  meeting such as IDWeek) to the conference abstract tables and hands published papers to the PubMed and OpenAlex
  connectors, with the question's topic as the search (#106, #111). Before, it marked every source "no", or
  marked surveillance sources "yes, fits" by word overlap. A named meeting narrows the answer to its own table; a
  meeting with no table here (CROI) goes to the hand-off; a question about how often abstracts became papers points
  to `get_publication_outlook`.
- A source's places are never read from its catalog `level` or `country`: who publishes a source is not where
  its rows are (a federal network such as RESP-NET covers selected counties in some states, and the abstract lists
  cover no country). Until a source declares its places (#223), it is "unknown" for any place, never a fit, and
  the reason names the place: NNDSS no longer fits a Detroit question, nor RESP-NET a Texas one (#111). A
  declared country never holds a city reported apart from its state.
- An RSV question reaches RESP-NET, whose condition words were dropped with its publisher's name, and a question
  about population reaches the Census denominator. Sources marked unknown are ranked by how few open questions
  they leave.
- The "Rows cover N condition labels" and "Rows mix measures" notes count only the rows returned, never series
  that matched but gave no rows (#112).
- The words `suggest_datasets` reads a question with (generic words, clinical abbreviations, GBD-modelled
  measures, literature phrases, the literature connectors it hands off to, and the cities it names in a next step)
  are declared in `routing_vocabulary.yaml` or read from the place list, never written into the code; a missing
  or malformed file is refused when it loads. No answer changes.
- Routing and answers from the MCP tests of 2 and 4 Dec 2026, read from the declarations rather than keywords
  (`suggest_datasets` keeps #185's declared coverage):
  - A question for DALYs, YLLs, YLDs, a ranking of causes or deaths gets the IHME GBD connector call as its first
    next step (`outside_registry`), then one line on what this registry holds for the condition. Where a catalog
    entry records that GBD has no cause (`gbd.no_cause`: Lyme disease, vaccination coverage, NCHS percent of
    deaths), the answer says so and makes up no call; such a note counts only when every source reporting the
    condition records one and no crosswalk maps it, so COVID-19 deaths keep their GBD call. `get_aligned_with_gbd`
    returns the observed rows even when no GBD cause is mapped, says why, and carries the publisher's lower and
    upper bounds. Its suggested call names a GBD measure only where the series measure means one whatever the
    source (cases: incidence, deaths: deaths); a rate or percent row names its GBD cause and says the matching
    measure isn't declared. A pathogen hand-off keeps the measure asked (DALYs) and names no empty place list, and
    a GBD cause named outright ("lower respiratory infections") gets the cause's own call. "Burden" alone is not a
    DALY word ("burden of disease" is).
  - "Vaccination coverage" and "died" now reach the coverage and NCHS deaths sources (a series' asked-for words
    and their synonyms in `semantic/_question_words.yaml` count, with no other word needed). A deaths question
    marks a source that reports the condition but no deaths as "no" ("holds percent figures, not deaths"). A
    city a source can't be said to report names the nearest place it does (its state).
  - `get_series` takes `sex` and `age_group` and reads the publisher's own subgroup rows where a semantic model
    declares them (`breakdowns`: HepTracker, NHANES, RESP-NET, NCHS deaths). The fixed "no source splits this by
    sex" refusal is gone. An age band's open end is kept when matching ("18+" never matches "<18 yr"), and
    `sex="both"` or `"all"` asks for no subgroup.
  - A plain disease question ("hepatitis B") no longer gets kindergarten vaccination coverage; coverage answers a
    question that asks about vaccination or coverage, and is labelled "Kindergarten Hepatitis B vaccination
    coverage". A nationwide series no longer says "nothing is shown for Michigan" under Michigan rows, and a
    source with no series that reports the condition is named. A broad term naming different conditions
    ("hepatitis") returns every condition's rows, each labelled, with a note naming the conditions and how to ask
    for one (hard rule 2); subtypes of one condition ("Q fever, Acute") are all shown, each labelled, and one
    disease spelled differently by two sources ("Hepatitis A", "Hepatitis, A, acute") is one condition.
  - Declines carry `refused:` and `next_step:` lines and named fields in CSV too. A decline for one source
    (`source_id`) names the other sources that report the condition (`served_elsewhere`); an analysis tool's
    decline keeps to the source asked for. When every source that
    reports a condition fails, the answer is a decline with each source's reason. "Did you mean: MMR" after MMR is
    gone: a label served as another kind of figure says so. `list_caveats` lists only the asked source's caveats
    (the geography notes moved to the catalog entries they concern). Licences show in plain words.
  - Every source carries a finished APA 7 data set citation (author, year or n.d., title, [Data set], publisher,
    retrieved date and URL; catalog `apa`), and every answer names its source in plain words. The server's
    instructions and each answer's presentation rules now forbid arithmetic of the model's own (adding rows,
    rounding ranges, bounds, lags, fractions, recalled codes): a total or difference comes from a tool, which
    works it out when asked. Hashes, snapshot ids and versions stay in the tool results, never in a reply.
- The analysis tools work on the figures a publisher computes itself, not only on case counts
  ([#404](https://github.com/jtouley/health-data-registry/pull/404)). `check_signal` applies CDC's
  historical limits to the 4-week mean of a weekly rate or percent (RESP-NET, NREVSS, NSSP, NCHS), by MMWR week.
  `get_trend` fits a least-squares line: through the logarithm of a rate or estimate (percent change, as SEER*Stat
  does) or through a percent (percentage points, Joinpoint's linear model), weighted by the published intervals
  where they exist, over the latest weeks of a weekly series (`weeks`, default 8). `compare_rates` gives the ratio
  and difference of two published figures, with Altman and Bland's interval from the published intervals where
  both have one, at the same MMWR week for a weekly series (`week`). `get_rate` returns the published rate rows.
  `age_adjust` returns the publisher's own age-adjusted rate beside its crude one where the semantic model declares
  it (`publisher_age_adjusted`; RESP-NET, semantic model 0.3.0). Each method is chosen from the declared measure,
  unit and interval, and named in the answer; nothing is branched per source.
- NNDSS caveat on case status (#174, item 1): it said case status isn't published, but 28 of CDC's own
  condition names carry it (14 end in Confirmed, 11 in Probable, and 3 in Total beside their Confirmed and
  Probable series), and 2 more end in Total without one (Q fever, a total of its Acute and Chronic subtypes, and
  CPO, with no parts published). The caveat, the contract (its `label` column too), the semantic model and the
  data conventions now say which names carry a status; that a Total, read from CDC's label as the total of the
  series beside it (not checked against the counts), may count the same cases twice when added to them; which
  names without a status sit beside ones that have it, with any overlap unconfirmed; and that every other name
  doesn't say which statuses its count includes. No number changes. The contract moves to 0.1.2, a
  metadata-only patch. A copy built with 0.1.0 is read only once the maintainer records its compatibility
  (`health-data-registry decide`, in a pull request of its own) or a release is rebuilt. In 0.1.0 the hosted
  server still serves NNDSS weekly unchanged, as one of the five sources kept live from the 25 Nov hub release.
- The hosted server (`serve --http`) refuses to start while `HDR_HTTPS_PROXY` is set, because behind a proxy
  the check against private or loopback addresses is advisory (#270). An operator whose proxy itself allows only
  the catalogued publisher hosts on public addresses opts in with `HDR_PROXY_ENFORCES_ALLOWLIST=1`
  (docs/dev/hosting.md). Its other startup refusals (a bad limit such as `HDR_PAGE_CHARS`) now print a plain
  message instead of a traceback too. Nothing changes for clinicians, local use is unchanged, and the Space sets
  no proxy.
- Release blockers from #173, where the served path returned wrong numbers:
  - NNDSS's `-` (no reported cases) is read as not reported (the maintainer's declaration of 25 Nov 2026). It
    comes back empty with its flag, never as 0 and never as a rate: `get_rate` gives no rate, `compare_rates`
    refuses, `get_trend` leaves the year out and names the flag, and `check_signal` refuses any 4-week window
    with a `-` week, which is common for rare conditions. The measles trial row "Imported 2024" is now empty
    with flag `-`, not 0.
  - Weekly counts, or year-to-date counts, are never added across weeks into a year (late reports reach only
    the year-to-date count), in the metric compiler and in `query_sql`.
  - A `query_sql` sum across places leaves the publisher's total rows out of that sum and says so; a sum that
    meets an empty value stops, and so does one that filters out the empty values first. These rules cover
    sums only.
  - *C. auris* screening (colonisation) gets no rate per 100,000 people, from the NNDSS contract's new
    `notIncidence` declaration (the maintainer's declaration); its counts are still returned.
  - `refresh` exits non-zero when a development sample (`--max-rows`) fails a blocking data check, and every
    answer from that sample says which check failed.
- A summed count never adds up labels that overlap or count different things (hard rule 2). Semantic-model
  dimensions say `non_additive: true` or `false`, and each `true` says why in plain words
  (`non_additive_reason`), which the refusal and `describe_dataset` show. A metric or series that neither picks
  one value of such a dimension nor shows each value on its own row is declined in plain words with a next step.
  `query_sql` applies the same rule to a typed `sum()`: each such column is filtered to one value in WHERE or
  grouped by, and a column a model leaves undeclared counts as such. Before, a weekly NNDSS count asked for
  without a condition added every label together, including Confirmed, Probable and Total and animal rabies.
  The tools always picked one label, so their answers don't change.
- `validate` refuses a summed metric that keeps the publisher's total rows while adding up a place or group
  declared additive (NNDSS areas add up only once TOTAL, US RESIDENTS and the divisions are excluded).
- Every percent, estimate or rate names the publisher's uncertainty bounds, in the same units, or says
  `uncertainty: none` and why in plain words; a bound measure no metric returns is a load error. A row whose
  interval is empty says so.
- The CDI total case count is read as the one published Total cell (grouping 'All cases'), not a sum. An empty
  published cell, there or in any other figure read as published, comes back as "suppressed or not published",
  never a blank.
- Semantic-model versions: CDI, NNDSS and RESP-NET 0.2.0; Detroit annual and ED-visit models 0.1.1.
- NHSN contract: two quality rules check that the confidence interval is filled wherever the percent resistant
  is, and only there, as the publisher's column descriptions state.
- The Trusted gate's allowlist can take entries again. A test required it to stay empty, and the gate forbids
  changing that test in the pull request that adds an entry, so no allowlist pull request could pass. The test
  now checks that every entry is well-formed instead: it parses, its path is a plain path under an existing
  top-level directory of this repository (a file a later pull request adds counts), and it has a comment above it
  saying why.
- HepTracker (contract 0.2.0, a rules change) says that its groupings re-count the same cases and are never added
  to each other or to the Total, and warns if region rows ever hold anything but hepatitis B and C deaths, or risk
  rows anything but acute hepatitis A, B and C cases (the layout on 4 Dec 2026). Its caveats now say CDC publishes no
  interval, that reported cases are not all infections, and that region rows held deaths only on 4 Dec 2026.
- NSSP laboratory and emergency department sources: caveats say that some states have no laboratory percent at
  all, that a week with 0 tests has no percent and is not suppressed, and that county coverage differs by state and
  week (the lists read on 4 Dec 2026 are open questions in the contracts). The ED contract (0.1.1) says its one build
  number per load was observed, not checked; the lab contract (0.1.2) records as an open question that CDC states no
  completeness rule for the latest week.
- The ABCs pneumococcal mart no longer calls its rounded numbers of cases, deaths and survivals "not a national
  estimate". CDC's dataset description says ABCs reports describe estimated numbers in the United States, so those
  rows now say it isn't stated whether a count is for the surveillance areas or CDC's US estimate (#683). The
  catalog caveats and the case and death series say the same.
- Its shares labelled Percent, published between 0 and 1, are read as shares, not as percents, so 0.25 is never
  shown as 0.25%.
- All five ABCs marts (pneumococcal, group A and B strep, H. influenzae, meningococcal) now have the same
  `unit_note` column. It says on each row CDC labels Percent that the value is published from 0 to 1 and shown as
  sent (#692).
- Group A strep and meningococcal (CDC ABCs): the case and death series now name their place as "the ABCs surveillance
  areas or the United States (CDC does not say which)", as pneumococcal's do, so an answer that refuses a place reads
  as a whole sentence (#704).
- NNDSS weekly answers say, beside the C. auris figures, that CDC's figure for a year in the next year's table can
  differ widely from that year's own year-end figure, in either direction (United States 2022: 1,319, then 1,001;
  Illinois 2022: 165, then 403), and that CDC doesn't say whether the two count the same cases or why they differ.
- `get_rate`, `compare_rates` and `get_trend` no longer say a restated figure "takes in reports that arrived later"
  or that "much of the gap is likely late reports": the publisher says neither, so the note now says it doesn't say
  why the two figures differ.
- `suggest_datasets` no longer rules out a source because the question also names a place at a level the source
  doesn't report. For "Legionella, syphilis and hepatitis C cases in Detroit and Wayne County, 2014-2024", the
  Detroit Health Department's annual source was a "no" ("not county"). It is now listed as may-answer, saying it
  goes down to city and state only, so it may answer for some of the places asked and not others.
- The hosted server answers a failure inside its MCP app, outside any tool, in plain words instead of a bare
  "Internal Server Error".
- A tool call with an argument name the tool doesn't take is declined in plain words, naming it and the nearest
  name the tool takes ("get_rate has no argument 'location'… The nearest name get_rate takes: 'locations'").
  Before, the server dropped the unknown argument silently and answered for every place. A missing argument, a
  value that can't be read (with what the argument takes, such as "a whole number, such as 2023") and an unknown
  tool name are declined the same way instead of with a raw validation error. The caller's values are never
  repeated back.
- On the hosted server, `get_rate`, `compare_rates` and the other analysis tools answer from a live source when
  one holds the figures. Before, a matching source that isn't live yet (NNDSS annual tables) made the whole answer
  a refusal, even for US legionellosis 2023, which NNDSS weekly answers (2.034 per 100,000). The source that isn't
  live is named beside the answer, marked not yet live. A question that only sources not yet live could answer is
  still refused.
- `suggest_datasets` names the years a source lacks when it holds only part of the years asked, beside its verdict:
  for "legionellosis in Michigan 2014-2024", NNDSS weekly now says "holds 2022 onward only, so nothing for 2014 to 2021".
  Among sources otherwise equal, the one that holds more of the asked years comes first. Before, a source that held
  any of the asked years said nothing of the rest.
- A source that covers a single year shows it as "2023" rather than "2023-2023" in `list_sources`,
  `search_datasets`, `describe_dataset`, `suggest_datasets` and the `query_sql` notes.
- The five ABCs marts (pneumococcal, group A and B strep, H. influenzae, meningococcal) now choose a row's
  `coverage_note` from CDC's exact labels: a number of isolates only where a Counts row sits in a Number of isolates
  view or stratum (group A and B strep and pneumococcal), and a rate only where the unit is Per 100,000 population. A
  row in a topic, view or unit CDC adds later gets a neutral note pointing to its own labels, and a warning test counts
  such rows, instead of being called a rate or a number of isolates (#705).
- The fetch log no longer records a followed redirect as a failed fetch. A source whose type checks and follows
  each redirect itself (a link resolved from publisher metadata, such as the CMS HAI sources, or an `html_table`
  listing) is fetched one request at a time, so each redirect came back as "The link redirected more than 0 times"
  with `status: error`, even when the load succeeded. Once the type asks for the address the redirect pointed to,
  that hop is a row with `status: redirected` and `redirected_to` (the address, with any key removed). A redirect
  the type refuses (out of scope, or one hop too many) stays an `error` row, with `redirected_to` and the reason it
  was not followed (#642).
- Suggesting datasets for a long question is about ten times faster. The registry-wide reading of the question's
  condition words is done once per question, not once per source, so the time no longer grows with the square
  of the catalog's size.
- Asking for the United States with a CDC ABCs count of cases or deaths (pneumococcal, group A strep,
  meningococcal) no longer gets an answer that contradicts itself. The count may be CDC's national estimate (#683),
  so the answer now says "it is not shown as the figure for the United States, since the publisher does not say
  that it is", instead of "not for United States". A state is still told nothing is shown for it (#747).
- The group A strep count labels drop "areas or US estimate not stated", which the place shown beside them
  already says.
- `age_adjust` and `check_signal` now say when a figure counts deaths or hospitalized patients rather than cases, as
  `get_rate`, `compare_rates` and `get_trend` already did (#753). An age-adjusted rate of deaths is named a death
  rate, and one of hospitalized patients a rate of hospitalized patients, never a case rate. A signal on such a
  series means more or fewer deaths or hospitalized patients than usual for those weeks, not more cases.
- `compare_rates` by group (`group_by`) through a source that holds each group as its own series compares the two
  groups asked once, named for the grouping, instead of once per series under a third group's name.
- A publisher's flag column, and the meaning generated from it, no longer gets a dbt fill-rate warning
  (`<model>_<flag>_filled`, `not_all_empty`) when it is empty: an empty flag means the publisher flagged nothing (CMS's
  national HAI file, with no footnotes), a clean release, not a renamed field. The read path's fill-rate checks
  (`quality.fill_rate_rules`) already left flag columns out; staging, the generated marts and the data product views
  now match them (#644). Hand-written marts and marts that read a period model follow in #730.
- On the hosted server, search_datasets, suggest_datasets and list_sources now name a catalogued source that
  matches the question but isn't live there yet (for example CDC ArboNET for West Nile virus), marked "not yet
  live", with its publisher and the publisher's own page for the data, and no figures. Before, a physician could be
  told the registry had no data at all. The refusal for a source that isn't live names the same page as its next step.
- When no source matches, the answer now tells the assistant to say so, to name the publisher that collects the
  data if it knows it (as general knowledge, not from this registry), and not to present figures from news reports
  or memory as surveillance data.
- A source that splits by a subgroup but has no label for the group asked now lists the labels it has, with a next
  step, instead of leaving its rows out without a word. The labels are those of the series asked about only.
- Asking for two subgroups of a source whose two breakdowns read one column (NHANES sex and age) no longer returns
  the second group's row labelled as both.
- In the five ABCs marts (pneumococcal, group A and B strep, H. influenzae, meningococcal), a count of cases,
  deaths or survivals no longer names the ABCs surveillance areas as its place. Its `place` now reads "ABCs
  surveillance areas or the United States (CDC does not say which)", and its `place_level` "pooled surveillance
  sites or the nation (CDC does not say which)", as its `coverage_note` and the semantic models already say (#703).
  Meningococcal's NNDSS Total cases row reads "not stated (a count CDC labels NNDSS)" in both columns. Rates,
  shares and numbers of isolates still name the ABCs surveillance areas. A row of a kind the coverage note does not
  yet describe reads "not stated", pointing to `coverage_note`, and a warning test counts such rows.
- The conference abstract tags no longer read everyday words as acronyms: "state of the art", "bowel prep" or "a
  pep talk" no longer tag an abstract as HIV or HIV prevention, "40 TB of data" no longer tags it as tuberculosis,
  and a title set all in capitals no longer tags one from these words. ART, PrEP, PEP, TB and STI written in
  capitals in ordinary text still do. An abstract that writes "art" or "prep" in lower case for the drugs ("same-day
  prep initiation") now loses that tag unless it also says HIV, antiretroviral or pre-exposure prophylaxis.
  Stored abstracts take the corrected tags at their next harvest, so until then a search still finds them by
  their old tags; a search's own words ("art") still match those words wherever they appear.
- `age_adjust` names what a series counts (#759). Its refusals say "counts of deaths" or "counts of hospitalized
  patients" for those series, never "case counts", and its answer gains a `measure` column (cases, deaths or
  hospitalized) saying what the `cases` column holds, as `get_rate`'s answer does. Its Method note says each age
  group's row is "its count over its population", and the notes and refusals that `age_adjust` and the other
  rate tools give beside the publisher's own figures say "counts", not "case counts".
- `describe_dataset` and `get_provenance` say what the loaded copy holds: its total rows, the rows under each flag
  value with the meaning the contract gives it, and each date or number time dimension's first and last value
  with how many distinct values there are and how many years are missing between them. Such a dimension in
  `dimension_values` is given as first, last and count, never as a list cut at 300; a text one (a season such as
  '2024-25') is still listed value by value. The old "Total rows" line, which names the publisher's summary rows,
  is unchanged. Read from the loaded copy only, never downloaded, and counted once per copy.
- When `query_sql` refuses a column the tables don't have, the refusal now lists the real columns of each source
  the query reads (`available_columns`) and asks again with one of them.
- Provenance columns give the snapshot id and the contract version apart (`audit_snapshot_id`,
  `audit_contract_version`), and no answer calls a snapshot id the data's "version".
- The hosted server no longer refuses an answer for its length: an answer over `HDR_MAX_RESULT_CHARS` is served
  whole. `list_sources` and `list_caveats` with no filter are no longer refused on the hosted server.
- When the open data release the hosted server reads can't serve a source (the source isn't in it, it hasn't
  passed the go-live checks for the way it is read now, or it was built for another way of reading it),
  suggest_datasets now says so in plain words, giving the same reason get_series gives when asked for the numbers.
  The reason no longer names a release tag.
- get_aligned_with_gbd, like get_series, now declines in plain words with each source's reason when no source
  could be read, instead of returning an empty table. The GBD hand-off is still shown beside it.
- A private store whose hub read token is wrong, expired or not permitted is now refused in plain words, under its
  own refusal code (`private_store_token_refused`, so the hosted counters show it apart from other store problems),
  instead of being treated as a store not reached. Before, a bad token quietly sent every MDHHS STI question to
  michigan.gov live, and no one heard of it (#769). The refusal is kept for an hour, so each question doesn't send
  the same bad token again. A dataset not created yet or not visible to the token, which the hub can't tell apart,
  or a hub that can't be reached, is still treated as not reached, now with a warning in the server's log.
- A rate computed from a count of some ages only is divided by the population of those ages (#817). CDC's HIV
  diagnoses (the AHEAD sources, and AtlasPlus once it lands) count people aged 13 and over, but `get_rate`,
  `compare_rates` and `get_trend` divided them by the whole population, so their rates were too low. A semantic
  model now declares the ages a count covers (`ages`), and the Census population by age gains the population aged
  13 and over, by state and for the nation. Where no population of those ages is loaded for the place and year
  (counties, Puerto Rico, or years before 2020), the rate is still given, divided by the whole population, and the
  answer says so, and that the rate is lower than the rate among those ages. A comparison says when its two rates
  had different denominators and gives the same comparison with both on the whole population beside it, and a
  trend never mixes the two.
- A subgroup get_series can't read for a series is now said as "get_series can't read it by sex", never as the
  publisher not publishing it.
- Asking NHSN for sex and age group together is said plainly instead of returning an empty table.
- CDC's AtlasPlus HIV counts (diagnoses, deaths, prevalence and AIDS, `cdc_atlasplus_hiv_historic`) now say they
  count persons aged 13 and over, so a rate computed from them is divided by the Census population of those ages
  where one is loaded, as the AHEAD counts are (#859).
- A source's series that is already one group's own figure (CDC's TB rate for one race and ethnicity group or one
  age group) is no longer said to be "not published by race and ethnicity" when `get_series` is asked for a group.
  The asked group's own published rate is now returned beside its count ("TB in people 65 and older" gets CDC's
  rate for that age group too), and the answer says how to see the other groups side by side. The all-groups
  'Total cases' row is no longer listed as one of the groups a source has.
- On the hosted server, `search_datasets`, `suggest_datasets` and `list_sources` now also apply the hub release's
  own go-live check, from the release's manifest alone (#814). A source whose release fails that check is now
  marked "not yet live on this server" with its publisher's page. For example, a release published before the
  source passed, or one that passed for an earlier way of reading it. Before, such a source was shown as fitting
  and then refused when `get_series` read it.
- `get_series` pinned to one source no longer says that source "counts no cases" when its own case counts are
  among the rows answered (#818). A source's gated series (deaths, prevalence) no longer trigger that pointer
  when its ungated diagnoses series answered too.
- A subgroup asked for (sex, age group, or race and ethnicity) is now matched against the labels of the series' own rows,
  not every row of the table (#818). The labels are read under the series' metric filters. A housing question
  for transgender women, whose survey rows publish no such group, now says the group isn't published for that
  series and lists its own labels. Before, it borrowed a label from the table's other series and then said no
  row matched the place.
- A catalog's `not_a_human_case_count` now applies to a series through its condition and through the condition
  label its filter pins, as well as through its label (#645). The catalogs key it by the publisher's condition
  label, and a series' label is often a longer description, so the declaration could miss: a rate from such
  counts is now labelled as not a rate of disease in people wherever the catalog says so. A published
  confidence limit carries its figure's note, and a series with both this and a contract's notIncidence gets both
  notes. No answer changes
  today: the sources whose declarations missed (`cdc_arln_cauris`, `cms_hai_state`, `cms_hai_national`) publish no
  count series that a rate is worked out from.
- The hosted server's image builds again from a release: `space/Dockerfile` copies `config/condition_matching.yaml`
  (the condition-matching rules), which the package has needed since #416. A test checks that the image copies every
  file and folder the wheel build reads, to the same place.

[Unreleased]: https://github.com/jtouley/health-data-registry/compare/v0.1.10...HEAD
[0.1.10]: https://github.com/jtouley/health-data-registry/releases/tag/v0.1.10
[0.1.9]: https://github.com/jtouley/health-data-registry/releases/tag/v0.1.9
[0.1.8]: https://github.com/jtouley/health-data-registry/releases/tag/v0.1.8
[0.1.7]: https://github.com/jtouley/health-data-registry/releases/tag/v0.1.7
[0.1.6]: https://github.com/jtouley/health-data-registry/releases/tag/v0.1.6
[0.1.5]: https://github.com/jtouley/health-data-registry/releases/tag/v0.1.5
[0.1.4]: https://github.com/jtouley/health-data-registry/releases/tag/v0.1.4
[0.1.3]: https://github.com/jtouley/health-data-registry/releases/tag/v0.1.3
[0.1.2]: https://github.com/jtouley/health-data-registry/releases/tag/v0.1.2
[0.1.1]: https://github.com/jtouley/health-data-registry/releases/tag/v0.1.1
[0.1.0]: https://github.com/jtouley/health-data-registry/releases/tag/v0.1.0
