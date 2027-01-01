---
paths:
  - "src/**"
  - "scripts/**"
  - ".github/**"
  - "catalog/**"
  - "contracts/**"
  - "semantic/**"
  - "transform/**"
---

# Scope

Full text of these hard rules; CLAUDE.md, "Hard rules", has the short forms.

## Rule 11

11. **Infectious disease, its denominators, its covariates and place-code reference lists** for now
    ([ADR 0019](../../docs/adr/0019-covariates-for-infectious-disease-rates.md),
    [ADR 0030](../../docs/adr/0030-place-code-reference-lists.md)). Don't add datasets from other fields
    until ID passes its evaluation bar. Population denominators (Census) are allowed: they serve only as the
    denominators of infectious-disease rates. Existing `census_county_pop` and `census_state_pop_age` stay
    denominators and are not replaced. Covariates that explain infectious-disease rates (e.g. CDC/ATSDR's
    Social Vulnerability Index) are allowed, with research area `covariate` and no conditions, series or GBD cause.
    They are served only beside an infectious-disease answer, never as a topic of their own; the rate tools never
    use them as a denominator; and they are area-level only (rule 4). They open no new fields of medicine.
    Place-code reference lists that key infectious-disease, denominator and covariate rows are allowed, with
    research area `reference` and no conditions, series or GBD cause. They are internal, inputs of dbt's `dim_place`
    only: no tool has them; never a condition, series, rate or denominator; they are area-level only (rule 4); and
    they open no new fields of medicine.
