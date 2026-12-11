{#
  flag_value_status_pattern: the one description of the value_status labels of the adult coverage facts
  (fct_cdc_covid_adult_coverage, fct_cdc_rsv_adult_coverage), which their model contracts' derivedBy writes:
  'published' or 'empty', then '; publisher flag <code>' with the publisher's flag as sent, or '; no flag published'.
  The flag is named and given no meaning: what a code means is a fact for the codebook or a maintainer's reviewed
  declaration in the contract (hard rule 1). transform/tests/fct_adult_coverage_value_status_is_a_known_label.sql
  checks every row against it.
#}
{% macro flag_value_status_pattern() %}
{{ return('^(published|empty); (publisher flag .+|no flag published)$') }}
{% endmacro %}
