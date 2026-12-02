-- The Census population dimension keeps every row of the intermediate model, builds each FIPS code from its two
-- published parts, and marks exactly the state rows as totals. Returns a row for each break: a row count or a
-- population total that differs from int_census_county_pop (a filter, join or change added later), a FIPS code
-- that isn't the state code followed by the county code, or a total flag that disagrees with the place level.
with counts as (
    select
        (select count(*) from {{ ref('dim_census_county_pop') }}) as dim_rows,
        (select count(*) from {{ ref('int_census_county_pop') }}) as intermediate_rows,
        (select sum(population) from {{ ref('dim_census_county_pop') }}) as dim_population,
        (select sum(population) from {{ ref('int_census_county_pop') }}) as intermediate_population
)
select 'row count' as problem, cast(dim_rows as varchar) as detail
from counts
where dim_rows <> intermediate_rows
union all
select 'population checksum', cast(dim_population as varchar)
from counts
where dim_population is distinct from intermediate_population
union all
select 'fips_code', fips_code
from {{ ref('dim_census_county_pop') }}
where fips_code <> state_fips || county_fips or length(fips_code) <> 5
union all
select 'is_total_row', place_level
from {{ ref('dim_census_county_pop') }}
where is_total_row <> (place_level = 'state')
