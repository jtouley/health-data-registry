-- Fact: NORS outbreaks (contracts/models/fct_cdc_nors_outbreaks.odcs.yaml).
-- Every row of the intermediate model, none removed and no published value changed. etiologies_listed counts the
-- semicolon-separated entries CDC wrote in etiology (column description: several etiologies are separated by a
-- semicolon); hospitalized_status and deaths_status say where a count is empty, which is never read as 0.
select
    year,
    month,
    state as place,
    primary_mode as transmission_mode,
    etiology,
    serotype_or_genotype,
    etiology_status,
    case
        when etiology is null or trim(etiology) = '' then 0
        else cast(length(etiology) - length(replace(etiology, ';', '')) + 1 as integer)
    end as etiologies_listed,
    setting,
    illnesses,
    hospitalizations as hospitalized,
    info_on_hospitalizations as cases_with_hospital_information,
    deaths,
    info_on_deaths as cases_with_survival_information,
    food_vehicle,
    food_contaminated_ingredient,
    ifsac_category,
    water_exposure,
    water_type,
    animal_type,
    case when hospitalizations is not null then 'published' else 'not reported' end as hospitalized_status,
    case when deaths is not null then 'published' else 'not reported' end as deaths_status,
    _snapshot_id,
    _raw_sha256
from {{ ref('int_cdc_nors_outbreaks') }}
