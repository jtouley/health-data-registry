-- Tags of conference abstracts, private tier (contracts/models/fct_research_abstract_tags.odcs.yaml): one row per
-- abstract and tag, from the '; '-separated tag lists of fct_research_abstracts (our own word-rule tags, never a
-- publisher value). Each value is trimmed; the empty pieces a list can't hold a tag in are not rows. Nothing is
-- added up: an abstract counts under each of its tags. Built only with the private tier on.
with tags as (
  {%- for kind in ['condition', 'design', 'data_source', 'geography'] %}
  select
    source_id,
    doi,
    '{{ kind }}' as tag_kind,
    trim(unnest(string_split({{ kind }}_tags, ';'))) as tag,
    conference,
    year,
    granularity,
    store_version
  from {{ ref('fct_research_abstracts') }}
  where nullif(trim({{ kind }}_tags), '') is not null
  {% if not loop.last %}union all{% endif %}
  {%- endfor %}
)

select source_id, doi, tag_kind, tag, conference, year, granularity, store_version
from tags
where tag <> ''
