-- Fact: NIS-Teen vaccination coverage (contracts/models/fct_cdc_nis_teen_coverage.odcs.yaml). Every row of the
-- intermediate model, none removed and no value changed: the estimate and CDC's interval text are carried as sent,
-- and value_status says when an estimate is empty naming NA (CDC: not applicable) and an empty text alike.
select
    vaccine,
    dose,
    geography as place,
    geography_type as place_kind,
    year_season as survey_year,
    dimension_type as group_kind,
    dimension as population_group,
    coverage_estimate as coverage_percent,
    ci_95,
    population_sample_size as sample_size,
    case
        when coverage_estimate is not null then 'published'
        else 'no estimate: CDC published NA or nothing'
    end as value_status,
    _snapshot_id,
    _raw_sha256
from {{ ref('int_cdc_nis_teen_coverage') }}
