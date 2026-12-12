{#
  Generic data tests the generated schemas use (transform_gen.py). Each returns the rows that break it.

  one_row_per_key: the contract's primary key holds once per load. A duplicate is a data finding that fails the
  build, never something staging resolves by dropping a row (hard rule 2).
  not_all_empty: a column the contract expects to carry values is not empty in every row of a non-empty load.
  An all-empty column passes every value check, and a renamed publisher field would load that way.
#}
{% test one_row_per_key(model, columns) %}
select
  {% for c in columns %}{{ adapter.quote(c) }}, {% endfor %}
  count(*) as rows_with_this_key
from {{ model }}
group by all
having count(*) > 1
{% endtest %}

{% test not_all_empty(model, column_name) %}
select count(*) as rows_in_load
from {{ model }}
having count(*) > 0 and count({{ adapter.quote(column_name) }}) = 0
{% endtest %}

{#
  one_level_per_place: a mart whose places are of mixed kinds (the nation, states, a city, territories) declares the
  column giving each row's kind (its contract's conformedDimensions place.level). A place key read at two levels
  would put rows of different kinds in one comparison. Returns each such place with its levels; generated as a
  warning, so every row is kept and the warning names the place (hard rule 2). An empty level counts as a level of
  its own ('<none>'), so a place with a level on some rows and none on others is named too.
#}
{% test one_level_per_place(model, place, level) %}
{%- set lvl = "coalesce(cast(" ~ adapter.quote(level) ~ " as varchar), '<none>')" %}
select
  {{ adapter.quote(place) }} as place,
  count(distinct {{ lvl }}) as levels,
  string_agg(distinct {{ lvl }}, ' | ') as levels_seen
from {{ model }}
where {{ adapter.quote(place) }} is not null
group by 1
having count(distinct {{ lvl }}) > 1
{% endtest %}
