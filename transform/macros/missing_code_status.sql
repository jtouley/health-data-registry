{#
  missing_code_status: whether a fact's estimate is there. Staging stores a missing code the source contract declares
  for the column (missingCodes) and an empty text alike as no value, so an empty estimate's label names both and gives
  no code a meaning; which codes are declared, and what each means, is in the source contract. No code or publisher
  is written here. missing_code_status_label() is the one label for an empty estimate, which the marts' singular
  tests check against.
#}
{% macro missing_code_status_label() -%}
{{ return('no estimate: the publisher sent a missing code or nothing') }}
{%- endmacro %}

{% macro missing_code_status(column) -%}
case when {{ column }} is not null then 'published' else '{{ missing_code_status_label() }}' end
{%- endmacro %}
