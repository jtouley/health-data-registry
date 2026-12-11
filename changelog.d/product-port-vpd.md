### Added

- The vaccine-preventable diseases product's first port: `vpd_nndss_weekly` ("Is measles or pertussis rising, and
  what is coverage?"). A dbt view over the NNDSS weekly fact that keeps the labels of Haemophilus influenzae invasive
  disease, invasive pneumococcal disease, measles, meningococcal disease, mumps, pertussis, polio, rubella and
  congenital rubella syndrome, tetanus and varicella (25 labels, matched exactly as CDC writes them), and names each
  label's disease. Every count keeps CDC's flag and its meaning; nothing is summed, and labels under one disease stay
  separate rows. Coverage is a later port of the same product, never combined with cases. No tool reads it yet.
