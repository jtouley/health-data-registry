# 0031: Published case reports from PubMed, through E-utilities, into a private store

- Status: proposed
- Date: 2026-12-25

## Context

The registry held conference abstracts and no published papers, so a question about case reports of a rare infection
got nothing. PubMed is the National Library of Medicine's own index. A live search would send the clinician's words to
an outside service; the registry never does that.

## Decision

1. **One new adapter type, `eutils`** (ADR 0016's set is closed, so it is recorded here). No existing type reads XML
   or a search-then-fetch service. It takes one search term from the catalog and reads the records it selects through
   the shared fetcher: ESearch for ids, EFetch for records. ESearch gives PubMed's first 9,999 ids at most, so a larger
   selection is halved on the record's creation date until each part fits.
2. **A stored copy, never a live lookup.** The harvest job (`ingest`) fills a private store a publication year at a
   time. `find_prior_work` searches it with the conference abstracts.
3. **Private, never released.** NLM provides the data free and says some abstracts may be protected by copyright. The
   records stay in the source's private store, each shown with its citation, and every answer that searched them says
   they are courtesy of NLM and may not be the most current.
4. **A bounded first selection:** case reports indexed under infections of the heart, heart valves and large vessels,
   and of devices in the heart or blood vessels. A heart-assist device counts with any infection heading, because
   PubMed files most driveline infections that way.
   Widening is a change to the catalog's `term` (and the words that describe it), not to code.
   Widened on 25 Dec 2026 to add any infection with an organ or stem cell transplant, pregnancy, travel,
   immunosuppression or an immune deficiency (79,066 records, four times the first selection). Each year's manifest
   records the selection it was read under, so a year read under an earlier term counts as read in part until it
   is read again.
5. **Access.** `eutils.ncbi.nlm.nih.gov` is a US government host whose robots.txt disallows every path. E-utilities is
   NLM's documented service for programs, and the government-host policy (ADR 0016 section 4) overrides the disallow
   and records it. The pace is that policy's 10 seconds between requests, far under NCBI's three a second. No `tool`,
   `email` or key is sent.
6. **200 records a request.** The most EFetch is asked for, at the same pace, so a whole read takes few requests
   (changed 26 Dec 2026; it was 20). Each row's `source_url` is still the request it was read from, kept in the store
   and listed by `get_provenance`; an answer links each record by its own PubMed page instead. A `--years all` crawl
   that stopped part way carries on without fetching the years it had stored whole.
7. **Stored as sent** (ADR 0015). The store holds PubMed's own elements, inline markup kept and repeated or nested
   elements as JSON, plus metadata this registry adds (collection, year searched, word-rule tags, provenance). The
   `pubmed_record` staging step makes the readable columns on each read, the same SQL in the server and in dbt.
8. **Retractions.** A record PubMed types as retracted, or links a retraction notice to, is marked `retracted`.
   `find_prior_work` says so first in `record_type` and in a note, and `query_sql` names it whatever columns the
   query kept.
9. **A search PubMed can't read whole is refused.** An unknown heading gives a warning and a smaller count, so any
   warning but "No items found." stops the run before a stored year changes.
10. **Later retractions.** The weekly run also re-reads every record PubMed marks retracted, whatever its year.
11. **A busy answer is tried again.** "Search Backend failed" is PubMed's service being down, not a fault in the
    term. The run keeps what it saved, waits and asks again (`control_plane/ingestion.yaml`), and then stops; the
    next run goes on from there.
12. **Saved answers never undo a later read.** A resumed run replays saved answers; a stored record read after the
    answer that would replace or drop it stays.

## Consequences

- The store is read whole into memory to be searched. Measured on 25 Dec 2026 on copies of a sample of records,
  with the hosted query isolation: 80,000 records are 230 MB stored, about 1.5 GB of memory, 27 s for the first
  answer and 9 s after it. Every infection is about 378,000 records, an estimated 7 GB and 2 minutes, close to the
  server's 200 s limit: the search needs to cost less first.
- A stored year changes only when it is read again. The weekly run reads last year, this year and next, and every retracted record; older years need
  a run with `--years all` to pick up later indexing, errata and expressions of concern.
- NLM asks for large jobs at weekends or between 9 PM and 5 AM Eastern. The weekly run starts at 03:41 UTC on
  Wednesdays, inside that window.
