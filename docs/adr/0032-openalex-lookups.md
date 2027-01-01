# 0032: OpenAlex works behind the abstracts and case reports we hold, looked up into private stores

- Status: proposed
- Date: 2026-12-26
- Related: [ADR 0014](0014-bibliographic-registries-as-primary-routes.md), [ADR 0031](0031-pubmed-through-eutilities.md),
  issue #1301

## Context

The registry holds conference abstracts and PubMed case reports, but can't say whether an abstract became a paper or
who cites a report. The maintainer's decision of 26 Dec 2026 is to store OpenAlex's records for that, as well as
handing off to OpenAlex's own connector.

## Decision

1. **One new adapter type, `openalex`** (ADR 0016's set is closed, so it is recorded here). `doi` reads conference
   supplements and `eutils` one search term; neither can select by the ids other stores hold. The catalog entry
   names those stores (`openalex.seeds`). It is its own kind of ingest, `lookup`, with its own workflow.
2. **Not a copy of OpenAlex.** Only the works behind held records, and later the papers matched to them and their
   links.
3. **Two private stores:** `openalex_works` (one row per work, as sent) and `openalex_lookups` (one row per id
   asked, with the date and what came back, none included). The second is what lets "none found" carry a date.
4. **No abstract text.** OpenAlex states CC0 for every record, and also that it "does not ship plaintext abstracts
   for legal reasons", so the abstract is never asked for. Of each author the store keeps position, name, id and
   ORCID; affiliations stay in the raw answer. A list stops at 100 authors and OpenAlex gives no total, so for a
   cut work the job asks for its own record (free) and counts them.
   Both stores name a work by one id, `work_id` (W and digits), with OpenAlex's address in `id`; a dbt test holds
   every looked-up id to a row of the works.
5. **Primary sources.** OpenAlex is used here for matching and citations. Where the publisher's or PubMed's record
   of a work exists, it comes first.
6. **No spending limit of its own** (the maintainer's decision of 26 Dec 2026): the job asks for everything that is
   due, and OpenAlex's refusal once the day's allowance is used up is what ends a run early. Each run reports its
   counts in the job log: requests sent, the cost OpenAlex stated, the allowance it last said is left (`/rate-limit`,
   free, never saved), ids done and waiting, and refusals by kind. Nothing is decided from them.
7. **The key** goes only as an `Authorization` header to `api.openalex.org`. The adapter type names the variable,
   so no catalog entry can.
8. **It goes on where it stopped.** Each answer is saved with the shared checkpoint (ADR 0029). A run that was
   stopped (the day's allowance, its time, a publisher error, a killed process) first stores what the saved answers
   hold, then asks only what is left. Using up the allowance is a normal end, shown with the count left. A runner
   lost outright keeps what it last sent home, so the answers since (at most `flush_every_units`) are asked again.
9. **Private, never released.** OpenAlex's data is CC0, but which records were looked up follows private stores.

## The abstract-to-paper match (26 December 2026)

- **Candidates** are the works of the abstract's first author (OpenAlex's author id), from the year before the year of
  the abstract's record to three years after, asked a page at a time, one request for several authors. A walk of
  pages stopped partway keeps its pages and is taken up first by the next run. Where it can't be said whose a work
  is (its list cut at 100, or a merged id), or an author got none, the authors are halved until each is asked alone.
- **None found is said only of a settled walk.** A walk whose pages can't be followed or are refused, that gives
  fewer works than OpenAlex counted, that returns nothing for an author (not even the abstract) or a work that can't
  be read records that author as `not_settled`, with why. It is asked afresh, alone, on each
  later run, after the authors not yet tried. The run goes on with the other authors.
- **The rule** is SQL over the two stores (`int_openalex_works_follow_on_candidates`, private tier): words the two
  titles share, the abstract's authors also on the work (family name and first initial), whether the first author is
  the same, and the days between. Every candidate is kept with these. Other abstracts, and works OpenAlex types as
  conference abstracts, are not candidates. No model reads a title.
- **The thresholds** are the maintainer's, in `control_plane/openalex_match.yaml`, in a change of its own with the
  measured error and miss rates beside them. Without the file no candidate is marked likely or unlikely.
- A match is called a likely follow-on paper, never a confirmed one. A record with no DOI (CROI) is not matched;
  matching those by title is a later step.

## The follow-on table

After its walks, and after its stores are sent home, the lookup job pins those two stores alone and runs `dbt build`
over `fct_openalex_followups` and its parents: one row per abstract or case report, with the citation count, the
likely follow-on paper, whether the walks are settled and when it was read. "none" is written only when the
thresholds exist and every first author's walk is settled. The table is kept privately in the saved live tables'
shape. It is never part of a hub release and doesn't go through the release gate. A failed build or test keeps the
last copy and costs no data. Searches don't read it yet.

## Measuring the thresholds

Once every first author has been asked, the follow-on build draws candidate pairs from its own candidates table: up to
`sample_per_group` from each group of shared title words by shared authors, those with another first author included.
A judge reads the pairs without their scores. `openalex_sample.estimate` weights each by its group and gives the
error rate and the miss rate, with and without pairs led by another first author, each with a 95% interval. Neither
covers a paper the walks never found. A judgement measures the rule and is stored nowhere in the product.

## Consequences

- A record is asked for again every `recheck_days`, so citation counts and retractions are up to that old.
- A record with no DOI (CROI's abstract listing) is left out. Looking those up by title is a later step.
- A work OpenAlex files under another of its DOIs is found by asking again in halves, at a few more requests.
- A zero in `works_found` can mean the work was found under another DOI asked in the same request.
- A work that can't be read is counted in `works_unread`, kept in the raw answer, and holds nothing up.
- A DOI holding `|` or a comma can't go in a filter and is not looked up.
