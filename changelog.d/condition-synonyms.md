### Added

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
