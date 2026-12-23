{#- A failed data check qualifies a release; it doesn't hold it (ADR 0029, #243). dbt build skips everything after
    a failed error test, so one source's failure would hold every source. With HDR_CHECKS_QUALIFY set (the release
    build), a failure is reported as a warning while the test keeps its error severity: the release gate records it
    as a data failure from the two. A check that can't run still raises, and still holds. -#}
{% macro duckdb__get_test_sql(main_sql, fail_calc, warn_if, error_if, limit) -%}
  {%- set plain = dbt.default__get_test_sql(main_sql, fail_calc, warn_if, error_if, limit) -%}
  {%- if env_var('HDR_CHECKS_QUALIFY', '') -%}
    select failures, should_warn or should_error as should_warn, false as should_error
    from ({{ plain }}) checked
  {%- else -%}
    {{ plain }}
  {%- endif -%}
{%- endmacro %}
