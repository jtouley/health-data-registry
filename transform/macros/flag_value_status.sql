{#
  flag_value_status: whether a published estimate is there, with the publisher's flag named beside it exactly as
  published. It qualifies the row and removes nothing (ADR 0018: show every row with its flag; qualify, don't
  decide). No flag code is written here and none is given a meaning: what a code means is a fact for the codebook or
  a maintainer's reviewed declaration in the contract (hard rule 1), so any code the publisher sends is named as
  sent. Labels: 'published' or 'empty', then '; publisher flag <code>' or '; no flag published'.
  flag_value_status_pattern() is the one description of those labels, which the marts' singular test checks.
  It sits beside value_status(column) (macros/value_status.sql), the plain published / not published label other
  facts use, until #261 settles one convention for every fact.
#}
{% macro flag_value_status(estimate, flag) %}
case when {{ estimate }} is not null then 'published' else 'empty' end
    || coalesce('; publisher flag ' || nullif(trim({{ flag }}), ''), '; no flag published')
{% endmacro %}

{% macro flag_value_status_pattern() %}
{{ return('^(published|empty); (publisher flag .+|no flag published)$') }}
{% endmacro %}
