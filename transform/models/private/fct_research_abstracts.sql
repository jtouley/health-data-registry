-- Fact of conference abstracts, private tier (contracts/models/fct_research_abstracts.odcs.yaml): one row per abstract
-- DOI of each private-store abstract index, every row of each source's complete private partitions kept. The four
-- indexes are stacked as they are: nothing is removed, matched across conferences or added up. The abstract text is
-- never selected: an abstract is read at its DOI link, under its own licence. Built only with the private tier on.
{%- set sources = [
  ('apic_abstracts', ref('int_apic_abstracts')),
  ('icid_abstracts', ref('int_icid_abstracts')),
  ('idweek_abstracts', ref('int_idweek_abstracts')),
  ('shea_abstracts', ref('int_shea_abstracts')),
] %}
{%- for source_id, relation in sources %}
select
  '{{ source_id }}' as source_id,
  doi,
  conference,
  year,
  granularity,
  abstract_number,
  title,
  authors,
  session_type,
  session_title,
  category,
  journal,
  volume,
  issue,
  pages,
  published,
  doi_url,
  page_url,
  condition_tags,
  design_tags,
  data_source_tags,
  geography_tags,
  abstract_tier,
  abstract_licence,
  pubmed_pmid,
  pmcid,
  metadata_sources,
  metadata_terms,
  source_url,
  raw_sha256,
  -- The contract's retrieved_at_format rule checks this form (YYYY-MM-DDTHH:MM:SS+00:00) on every row; a value in
  -- any other form reads empty here and fails the column's not-null constraint, never a guessed time.
  try_cast(retrieved_at as timestamp) as retrieved_at,
  _snapshot_id as store_version,
  _raw_sha256 as store_sha256
from {{ relation }}
{% if not loop.last %}union all{% endif %}
{%- endfor %}
