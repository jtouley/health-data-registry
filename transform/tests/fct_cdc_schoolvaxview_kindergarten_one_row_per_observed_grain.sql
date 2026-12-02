-- Warning only: vaccine x dose or exemption type x place x school year was unique over the whole table on
-- 2026-11-25 and 2026-12-02, but the source contract leaves the key undeclared until a maintainer confirms it (open
-- question 'Grain'). Returns each combination published more than once; a repeat is shown, never resolved here.
{{ config(severity='warn') }}
select vaccine, dose_or_exemption_type, place, school_year, count(*) as rows_with_this_combination
from {{ ref('fct_cdc_schoolvaxview_kindergarten') }}
group by all
having count(*) > 1
