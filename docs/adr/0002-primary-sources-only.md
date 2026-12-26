# 0002. Primary sources only

- **Status:** Accepted
- **Date:** 2026-11-24
- **Spec:** "Privacy and licences"; README tab, proposed ADR 002 and "Sandbox problems seen"
- **Related:** [ADR 0014](0014-bibliographic-registries-as-primary-routes.md): DOI registration agencies and open
  bibliographic indexes a DOI resolves through (Crossref, OpenAlex, Europe PMC) are primary-source routes, not
  aggregators

## Context

The first C. auris draft leaned on news reports. Re-pulling the numbers from CDC NNDSS changed the finding:
Michigan plateaued rather than rose. Aggregators and news re-round, re-label and lag the publisher.

## Decision

Every catalogued source is the publisher of the data: a federal agency, a state or county health department, WHO or
another international agency. News sites, blogs, aggregators and other MCP wrappers are never a source. Each
catalog entry names the publisher and the publisher's own URL and codebook.

### One exception: HHS's hospital-level COVID-19 data (23 December 2026)

`hhs_hospital_capacity_facility` is read from the copy kept by Carnegie Mellon University's Delphi group. The
maintainer allowed it on 23 December 2026: "Use it, but note the source until we replace the prominence with the
actual source".

- **Why:** HHS published "COVID-19 Reported Patient Impact and Hospital Capacity by Facility" on healthdata.gov, which
  shut on 10 December 2026. On 23 December its address answered "endpoint retired", HHS's data inventory did not list
  it, and data.cdc.gov did not have it. HHS says inactive datasets will go to its digital archives.
- **What the source must say:** the figures are HHS's, read from Carnegie Mellon's copy and not checked against HHS's
  own file. The catalog's `copy_of` block holds this, and every answer from the source carries it.
- **When it ends:** when HHS's own file can be downloaded, the source points at it and `copy_of` is deleted.
- **How far it goes:** this source only. Another copy needs its own decision by the maintainer, recorded here.

### A note on OpenAlex (26 December 2026)

OpenAlex is also used to look up the works behind held abstracts and case reports, for matching and citations
([ADR 0032](0032-openalex-lookups.md)). Where the publisher's or PubMed's record of a work exists, it comes first.

## Consequences

- Every number traces to the body that produced it.
- Some data is harder to reach (PDF-only reports, odd portals) and needs a per-source adapter.
- Third-party MCP servers over CDC or WHO are prior art for which datasets to cover, not upstreams.
