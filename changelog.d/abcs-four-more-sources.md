### Added

- Four more CDC Active Bacterial Core surveillance (ABCs) tables, each a draft source and its mart on the pattern
  of `cdc_abcs_pneumococcal`: `cdc_abcs_group_a_strep` (data.cdc.gov 9y49-tura), `cdc_abcs_group_b_strep`
  (95m5-agj4), `cdc_abcs_haemophilus_influenzae` (uxwq-vny5) and `cdc_abcs_meningococcal` (8bda-nhxv), 1997 onward.
  Case and death rates by age, race and sex, rates by emm type, serotype or serogroup, counts, syndromes and, for
  the streptococci, antibiotic resistance. Every published cell is kept with its total-row flag and is never added.
  Rows CDC labels Percent are shown as sent, between 0 and 1. Every count row says it isn't stated whether it is
  for the surveillance areas or CDC's estimate for the United States (#683). Each row names the pooled surveillance
  areas, says CDC gives no interval, and carries CDC's 2010 note on missing data.
