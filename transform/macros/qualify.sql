{#- A failed data check qualifies a release; it doesn't hold it (ADR 0029, #243). dbt build skips everything after
    a failed error test, so one source's failure would hold every source. With HDR_CHECKS_QUALIFY set (the release
    build), a failure is reported as a warning while the test keeps its error severity: the release gate records it
    as a data failure from the two. A check that can't run still raises, and still holds. A check of what our own SQL built (rows kept, one
    row per key: release_gate.STRUCTURAL, the same pattern) is never downgraded: a double-counted figure is our
    error, not the publisher's. Only "1" or "true" turns this on. -#}
{% macro duckdb__get_test_sql(main_sql, fail_calc, warn_if, error_if, limit) -%}
  {%- set plain = dbt.default__get_test_sql(main_sql, fail_calc, warn_if, error_if, limit) -%}
  {%- set qualify = env_var('HDR_CHECKS_QUALIFY', '') -%}
  {%- if qualify not in ['', '1', 'true'] -%}
    {{ exceptions.raise_compiler_error('HDR_CHECKS_QUALIFY is ' ~ qualify ~ '; set it to 1 or true, or leave it unset') }}
  {%- endif -%}
  {%- set generic = model.test_metadata.name if model.test_metadata else '' -%}
  {%- set structural = modules.re.search(
      '_rows_raw_to_staging|rows_match|one_row_per_|_grain_unique|_grain_is_unique|one_level_per_place|_candidate_key_holds|_keeps_every_row',
      model.name ~ ' ' ~ generic) -%}
  {%- if qualify and not structural -%}
    select failures, should_warn or should_error as should_warn, false as should_error
    from ({{ plain }}) checked
  {%- else -%}
    {{ plain }}
  {%- endif -%}
{%- endmacro %}
