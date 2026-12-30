# 0027. Every source is served; a source is switched off by name

- **Status:** Accepted (the maintainer's decision of 22 Dec 2026)
- **Date:** 2026-12-22
- **Spec:** none; the maintainer, 22 Dec 2026, verbatim: "This ultimately becomes a question of the data marts, data
  quality, data contracts, and dbt build dictate the quality overall of the data. There is some testing at the end
  user or UAT piece that should or could be protected behind feature flags that allow us to turn on and off different
  data sets, but we should serve everything and make this more feature rich."
- **Amends:** [ADR 0024](0024-go-live-checks-qualify-not-block.md), whose last open question (whether the hosted
  server reads a restricted source that hasn't passed the question sets) this answers, and hard rule 17 in
  [CLAUDE.md](../../CLAUDE.md#hard-rules).
- **Related:** [ADR 0009](0009-licences-decide-mirroring.md) (licences decide what is mirrored; unchanged),
  [ADR 0018](0018-show-everything-qualify-dont-decide.md) (show everything; qualify, don't decide)

## Context

ADR 0024 stopped the question sets from holding back a `hosting: public` source, but kept them as a gate for every
restricted one: 15 sources (WHO, AHEAD, Michigan, Detroit and the conference abstracts) were refused on the hosted
server until 3 question sets passed. No set had ever been recorded as passed, so those sources were never served,
whatever their data was like.

## Decision

1. **The hosted server reads every source** it can read: public ones from the hub release, restricted ones live from
   the publisher or from their private store. The question sets hold nothing back. The refusal `not_checked_yet` is
   gone.
2. **Quality is decided before serving,** by the contract, the ingestion, the data checks, the marts and the dbt
   build. A data check that never ran still blocks (ADR 0018).
3. **The question sets are acceptance tests.** Their result still adds one note to an answer (ADR 0024, point 2), and
   what they find is fixed in the contract, the marts or the tools.
4. **A source is switched off by name.** `HDR_SOURCES_OFF`, a server setting, lists the source ids a deployment does
   not serve, separated by commas or spaces. It is empty by default. To every tool, a source switched off is one the
   registry doesn't have. An id that names no source stops the server from starting, with a message naming
   it, so a typing slip never leaves on a source someone believes is off. The start-up log names what is off. `refresh`,
   `validate` and publishing ignore the setting.
5. **Terms still hold, and abstract text is served.** Restricted data is never published or mirrored (hard rule
   10), and the abstract stores stay out of the hub release. Abstract search and `query_sql` give the abstract text
   held, with its citation, on the hosted server as locally, whatever `abstract_tier` says (amended by the
   maintainer on 23 Dec 2026: the abstracts are on public websites, researchers cite and paraphrase them, and a
   follow-up question about a study needs its methods and results). CROI's text, held in a store of its own, is served
   the same way.

## Consequences

- WHO, AHEAD, Michigan and Detroit questions are answered on the hosted connector as they are locally. Four sources
  are read through a browser (three Detroit dashboards and Michigan's measles dashboard), so they answer only where
  the server's image has one.
- A source with a problem can be turned off without a release: set the variable and restart the Space.

## Note, 30 December 2026: no hosted read of a publisher

The maintainer's decision of 30 December 2026 changes decision 1 and the first consequence above. The hosted server
still serves every source, and reads none from its publisher during a question: public ones come from the hub
release, live ones from their saved tables ([ADR 0009](0009-licences-decide-mirroring.md)'s note) and private-store
ones from their store. Where there is no usable copy, the answer says the figures aren't loaded yet and names the
publisher's page. A scheduled job loads it. The server's image no longer carries a browser.
