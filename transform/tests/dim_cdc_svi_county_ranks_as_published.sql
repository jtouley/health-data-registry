-- The SVI county dimension (contracts/models/dim_cdc_svi_county.odcs.yaml) keeps every rank as published. Returns
-- each row whose rank differs from the staged value it came from. The 0 to 1 ranges are the source contract's own
-- rules (rank_*_between_0_and_1, run on int_cdc_svi_county), and the edition is bound to the file by its rule
-- read_from_the_svi_2022_us_county_file.
select d.county_fips, 'a rank differs from the staged value' as broken
from {{ ref('dim_cdc_svi_county') }} as d
join {{ ref('stg_cdc_svi_county') }} as s using (county_fips)
where d.rank_overall is distinct from s.rank_overall
   or d.rank_socioeconomic is distinct from s.rank_socioeconomic
   or d.rank_household_characteristics is distinct from s.rank_household_characteristics
   or d.rank_racial_ethnic_minority is distinct from s.rank_racial_ethnic_minority
   or d.rank_housing_transportation is distinct from s.rank_housing_transportation
