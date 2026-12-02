-- Fact: ABCs Streptococcus pneumoniae (contracts/models/fct_cdc_abcs_pneumococcal.odcs.yaml). One row per published
-- figure, every row of the intermediate model kept and no value changed: each row carries the figure and its unit
-- as CDC published them, whether CDC published it (an empty cell says so, never a zero) and CDC's total-row flag.
select
    year,
    topic,
    viewby as view,
    viewby2 as stratum,
    units as unit,
    value,
    {{ value_status('value') }} as value_status,
    is_total_row,
    _snapshot_id,
    _raw_sha256
from {{ ref('int_cdc_abcs_pneumococcal') }}
