-- CDC's variant label NA (its meaning not stated by CDC; the contract's open question 'NA variant') is a key value
-- like any other: the fact keeps each NA row with the literal label 'NA', never read as an empty variant, and the
-- unmapped-labels queue holds no NA row because the catalog lists it. Returns a row for each break: a fact with no
-- NA row (the synthetic fixture has one, so something upstream dropped or nulled it), a fact row whose variant is
-- empty, or an NA row in flag_unmapped_labels.
select 'no NA row in the fact' as problem, cast(count(*) as varchar) as detail
from {{ ref('fct_cdc_covid_variants') }}
where variant = 'NA'
having count(*) = 0
union all
select 'empty variant' as problem, cast(count(*) as varchar) as detail
from {{ ref('fct_cdc_covid_variants') }}
where variant is null
having count(*) > 0
union all
select 'NA in the unmapped-labels queue' as problem, cast(row_count as varchar) as detail
from {{ ref('flag_unmapped_labels') }}
where dataset = 'cdc_covid_variants' and label = 'NA'
