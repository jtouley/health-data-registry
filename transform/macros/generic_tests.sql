{#
  Generic data tests the generated schemas use (transform_gen.py). Each returns the rows that break it.

  The live read never runs dbt: live._check_rule ports one_row_per_key, not_all_empty and one_level_per_place (and
  dbt's accepted_values and dbt_expectations' row count) to quality rules by hand. Change a test here and change it
  there too; scripts/live_mart_parity.py (make transform) fails when the two give a different verdict (#571).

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

{#
  keys_exist_in: every key of a mart (its columns) exists in another mart (to, its to_columns, in the same order).
  Generated from the semantic models' shared entities (a foreign entity naming another source's primary entity,
  transform_gen.entity_tests), as a warning: two private stores may hold different years, so a key with no partner
  is a finding for a maintainer, never a row removed. Returns each such key.
#}
{% test keys_exist_in(model, to, columns, to_columns) %}
select {% for c in columns %}m.{{ adapter.quote(c) }}{% if not loop.last %}, {% endif %}{% endfor %}
from (select * from {{ model }}) as m
where not exists (
  select 1
  from {{ to }} as t
  where {% for c in columns %}t.{{ adapter.quote(to_columns[loop.index0]) }} = m.{{ adapter.quote(c) }}{% if not loop.last %} and {% endif %}{% endfor %}
)
{% endtest %}

{#
  flags_have_meanings: no row has a filled flag with an empty <flag>_meaning, for the flags whose contract lists
  codes (the intermediate model writes the meaning from that list). One scan per model; a warning that returns the
  rows, each with its codes, since a publisher may write a mark its codebook doesn't list (hard rule 2).
#}
{% test flags_have_meanings(model, flags) %}
select {% for f in flags %}{{ adapter.quote(f) }}{% if not loop.last %}, {% endif %}{% endfor %}
from {{ model }}
where {% for f in flags %}(nullif(trim({{ adapter.quote(f) }}), '') is not null and {{ adapter.quote(f ~ '_meaning') }} is null){% if not loop.last %}
  or {% endif %}{% endfor %}
{% endtest %}

{#
  rows_match_sum: a stacked model has exactly the rows of the models it stacks, added up (the generated stacks
  declaration). Returns the two counts where they differ.
#}
{% test rows_match_sum(model, parts) %}
select rows_in_model, rows_in_parts
from (
  select
    (select count(*) from {{ model }}) as rows_in_model,
    {% for p in parts %}(select count(*) from {{ p }}){% if not loop.last %} + {% endif %}{% endfor %} as rows_in_parts
) as counted
where rows_in_model <> rows_in_parts
{% endtest %}

{#
  every_list_piece_has_a_row: an unnested model has, under each list's key, one row for every piece of that list
  that is not empty once trimmed, as the model's generated SQL splits it. Returns each list whose counts differ.
#}
{% test every_list_piece_has_a_row(model, from_model, key, separator, lists) %}
{% for code, column in lists.items() %}
select list, pieces, rows_in_model
from (
  select
    '{{ code }}' as list,
    (select count(*) from (
       select unnest(string_split({{ adapter.quote(column) }}, '{{ separator | replace("'", "''") }}')) as piece
       from {{ from_model }}
     ) as split where trim(piece) <> '') as pieces,
    (select count(*) from {{ model }} where {{ adapter.quote(key) }} = '{{ code }}') as rows_in_model
) as counted
where pieces <> rows_in_model
{% if not loop.last %}union all{% endif %}
{% endfor %}
{% endtest %}
