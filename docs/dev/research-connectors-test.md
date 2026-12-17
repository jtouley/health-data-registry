# Research workflow: manual test with authorized connectors

The "Refine my hypothesis" helper uses several connectors at once:

- this registry, for observed data and its conference abstract index;
- PubMed, for papers;
- the IHME GBD connector, for modelled estimates;
- OpenEvidence, where the clinician has an approved connection.

CI can't use the outside ones: it has no credentials for them, and it must not call them. So CI checks this
registry's side on synthetic data. A person checks the whole journey by hand, in a real client, with the
connectors they're authorized to use. This page is that manual test (#907).

## What CI checks, and what it doesn't

CI runs offline, on synthetic answers only:

- `tests/test_prior_work.py` checks that `find_prior_work`, on a synthetic abstract index, tells apart a known
  positive, a covered year with no match, a year the index doesn't hold and a store it couldn't read. It also
  checks that each answer says which conferences and years it searched.
- `tests/test_workflows.py` checks that the helper text asks for the search log, the closest-studies table and the
  disagreement table.

A green CI run means those pieces behave as written. It says nothing about a deployed server or an outside
connector: a mocked pass is not evidence that the deployed workflow works. Only the run below is.

## Before you start

- Use the deployed server you mean to test: the hosted connector, or a local `make serve` against a hub release.
  Note which release it serves. `list_sources` shows when each source was fetched; for the hosted server, the
  release is the one the hub serves.
- Check the tool list first. If a tool on main is missing from the deployed server (`find_prior_work`,
  `get_publication_outlook` or `choose_output_format`), compare the release path with #872 and #712 before calling
  it a code defect. A release behind main isn't a bug in the search.
- Authorize PubMed and the IHME GBD connector in the client. Leave OpenEvidence connected only if you have an
  approved connection.
- Use a question with no patient information, such as a population-level question about a reportable infection in
  a state.

## The run

Run "Refine my hypothesis" once with every connector you have, and once more with one optional connector not
connected. For each, check:

1. **A known positive.** Pick an abstract you have confirmed on the conference's own site, in a conference and year
   the index holds. `find_prior_work` lists it, and the search log has its DOI, or its conference, year and
   abstract number.
2. **A covered year with no match.** Ask about a topic you've confirmed has no abstract at that conference in a
   year the index holds. The answer says no abstract matched in the years searched and that this doesn't show the
   topic is unstudied. Claude doesn't call the question new on that alone.
3. **A year the index doesn't hold.** Ask for a year outside the index. The answer names it as not in the index,
   says part of the index wasn't searched, and Claude doesn't call the question new.
4. **A connector that is not connected.** The search log has a row for it, saying it wasn't searched. The
   observed-data part still runs, with what it covered stated. Claude doesn't fill the gap from memory.
5. **The tables.** The closest-studies table and the disagreement table are saved in the same artifact as the
   hypothesis card. A count from hospitals or other facilities and a count for a whole reporting area stay apart.
   A broader GBD cause is labelled context only, never an equal number.

## Record the result

Write one dated entry for the run in the maintainer's own notes, outside this repository:

- the date, the client, the server and the release it served;
- which connectors were authorized, and which was left not connected;
- each check above: passed, failed (what happened), or not run (why);
- the search log the run produced.

Keep no patient information, passwords, tokens or abstract text the publisher doesn't let us share in that entry.
Mark it "deployed run", never "passed in CI". A failure becomes an issue with what happened, the release and the
date. Before blaming the code for a missing tool or a stale answer, check the release path in #872 and #712.
