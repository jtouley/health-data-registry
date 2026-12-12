### Added

- The vaccine-preventable diseases data product, `contracts/products/vaccine_preventable.odps.yaml` ("Is
  measles or pertussis rising, and what is coverage?"), with its first output port `vpd_nndss_weekly`: a
  data product view of the NNDSS weekly mart that keeps the rows of 25 labels for Haemophilus influenzae
  invasive disease, invasive pneumococcal disease, measles, meningococcal disease, mumps, pertussis, polio,
  rubella and congenital rubella syndrome, tetanus and varicella, each checked against the catalog. Every
  column passes through unchanged, so each count keeps CDC's flag, its meaning and its status; nothing is
  summed. Vaccination coverage is a later port of the same product, never combined with case counts. No tool
  reads views yet (ADR 0020, proposed).
