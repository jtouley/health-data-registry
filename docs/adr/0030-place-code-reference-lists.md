# 0030. Place-code reference lists that key places

- **Status:** Accepted
- **Date:** 2026-12-23
- **Decision:** the maintainer's, 23 Dec 2026, in the iso-places conversation: widen hard rule 11 so place-code
  reference lists may be catalogued, used only to key places
- **Widens:** hard rule 11 in [CLAUDE.md](../../CLAUDE.md#hard-rules) ("Infectious disease, its denominators and
  its covariates")
- **Related:** [ADR 0002](0002-primary-sources-only.md) (primary sources only),
  [ADR 0004](0004-aligned-data-no-gbd-verdicts.md) (no GBD verdicts),
  [ADR 0007](0007-odcs-contracts-and-semantic-models.md) (contracts and the contract facts rule),
  [ADR 0009](0009-licences-decide-mirroring.md) (licences decide what is mirrored),
  [ADR 0012](0012-built-for-clinicians.md) (built for clinicians),
  [ADR 0016](0016-crawler-factory.md) (sources are config, not code),
  [ADR 0018](0018-show-everything-qualify-dont-decide.md) (show everything; qualify, don't decide),
  [ADR 0019](0019-covariates-for-infectious-disease-rates.md) (covariates; the earlier widening of hard rule 11)

## Context

Hard rule 11 allowed three kinds of source: infectious-disease data, population denominators (Census), and
covariates that explain infectious-disease rates.

A clinician can name a place any usual way ("Michigan", "US-MI", "Wayne County", "Georgia the country"). Answering
for the same place from every source needs one list of places, keyed by the publishers' own codes. Those codes
come from reference lists: WHO's GHO COUNTRY dimension, the Census Bureau's ANSI/FIPS and Gazetteer files, and
UN M49 where a country code is needed. ISO's own files are licensed and are not copied.

The iso-places build stopped at hard rule 11, because a place-code list is neither infectious-disease data, nor a
denominator, nor a covariate. The maintainer chose to widen the rule so those lists may be catalogued, used only
to key places. This record is that decision. It invents no broader exception.

## Decision

Hard rule 11 now allows four kinds of source:

1. **Infectious-disease data,** as before.
2. **Population denominators** (Census), as before: they serve only as the denominators of infectious-disease
   rates. Existing `census_county_pop` and `census_state_pop_age` stay denominators and are not replaced.
3. **Covariates that explain infectious-disease rates,** as before (ADR 0019).
4. **Place-code reference lists** that key infectious-disease, denominator, and covariate rows.

The guard on a reference list:

- **Used only to key places.** A reference list names places and their codes. It is never a topic of its own, never
  a condition, a series, a rate, or a denominator. Tools do not offer it as an answer of its own.
- **Never a denominator.** The rate tools divide only by the Census denominators. A reference list has no
  population column used as a denominator.
- **Area-level only.** Hard rule 4 still applies: a reference list describes a place, never a person.
- **No new fields of medicine.** Reference lists do not open the door to other fields' outcome data.

Which lists this decision covers, from the spec:

- WHO GHO COUNTRY dimension (ISO alpha-3 codes, names, WHO region). WHO's restricted terms stay out of a public
  release (hard rule 10).
- Census ANSI/FIPS for states and counties.
- Census Gazetteer or ANSI places for cities, because ISO has no city codes. The contract says so.
- ISO 3166-2 state codes such as US-MI: ISO's licensed files are not copied. US-`<postal>` is derived from the
  Census ANSI state list's postal abbreviations, and the contract says this is the Census postal code written as
  ISO 3166-2 writes it, citing the Census page and the date read.
- Country codes from WHO, Census, or UN M49.

Licence terms are recorded before any copy. Census US federal files may be public-domain if the publisher's terms
say so, cited.

Every other rule applies to a reference list as to any other source: a catalog entry, an ODCS contract that a
maintainer reviews, provenance on every result, the publisher's own primary source on a catalogued HTTPS host, and
its licence checked before anything is mirrored. The lists are catalogued sources, not hand-typed lists in git.

## Consequences

- A reference list's catalog entry names its research area `reference`, not `infectious_disease`, `denominator` or
  `covariate`.
- A reference list has no conditions and no named series, so `get_series`, `get_rate`, `compare_rates`, `get_trend`,
  `age_adjust` and `check_signal` never return its values as an answer.
- The code that keeps this guard ships with this decision, before the first reference source:
  `health-data-registry validate` refuses a reference source whose research areas are not exactly `[reference]`,
  or that declares `id_areas`, conditions, a GBD cause or a series; tools do not offer a reference source as an
  answer of its own (the same pattern as covariates in `tools.py`); and `describe_dataset` says it is a place-code
  list used only to key places.
- Each new reference list is reviewed against this guard before it merges: which places does it key, and at what
  area level?
