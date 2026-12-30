"""The settings of the abstract-to-paper rule (ADR 0032): control_plane/openalex_match.yaml, a maintainer's choice
(hard rule 16), read by dbt as ``source('control_plane', 'openalex_match')``.

The rule itself is SQL (``candidates_sql``), which `make contracts` writes as
int_<id>_follow_on_candidates for a source that asks for first authors' later works: it scores every candidate and
keeps it. Without the settings file no candidate is marked likely or unlikely.
"""

from __future__ import annotations

from pathlib import Path
from typing import Final

from pydantic import BaseModel, ConfigDict, Field

from health_data_registry.registry import load_yaml

TABLE: Final = "openalex_match"
CONFIG_PATH: Final = Path("control_plane/openalex_match.yaml")


class MatchRule(BaseModel):
    """When a candidate is a likely follow-on paper: by the same first author, dated within the window around the
    abstract's record, with at least this much of the title and of the abstract's authors in common."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    days_before: int = Field(ge=0, le=3_650)  # how long before the abstract's record a paper may be dated
    days_after: int = Field(ge=1, le=7_300)
    min_title_overlap: float = Field(gt=0, le=1, allow_inf_nan=False)
    min_shared_authors: float = Field(gt=0, le=1, allow_inf_nan=False)


def load(root: Path) -> MatchRule | None:
    """The settings, or None while the maintainer has given none."""
    path = root / CONFIG_PATH
    if not path.is_file():
        return None
    return MatchRule.model_validate(load_yaml(path.read_text(encoding="utf-8")))


def sql(root: Path) -> str:
    """The settings as one row of typed literals, or no row."""
    rule = load(root)
    types = {
        "days_before": "BIGINT",
        "days_after": "BIGINT",
        "min_title_overlap": "DOUBLE",
        "min_shared_authors": "DOUBLE",
    }
    values = None if rule is None else rule.model_dump()
    cells = ", ".join(
        f'CAST({"NULL" if values is None else repr(values[name])} AS {kind}) AS "{name}"'
        for name, kind in types.items()
    )
    return f"SELECT {cells}" + (" WHERE false" if values is None else "")


# The model's columns: (name, dbt type, description).
COLUMNS: Final[tuple[tuple[str, str, str], ...]] = (
    ("abstract_work_id", "varchar", "OpenAlex's id of the abstract's record (W and digits)."),
    ("work_id", "varchar", "OpenAlex's id of the later work by the abstract's first author."),
    ("abstract_title", "varchar", "The abstract's title as OpenAlex holds it."),
    ("title", "varchar", "The later work's title."),
    (
        "abstract_date",
        "date",
        "The date of the abstract's record, often the journal supplement's, after the meeting.",
    ),
    ("publication_date", "date", "The later work's publication date."),
    (
        "days_after_abstract",
        "bigint",
        "Days from the abstract's date to the work's; negative where the work is earlier.",
    ),
    (
        "title_overlap",
        "double",
        "Words of three letters or more in both titles, as a share of the words in either, from 0 to 1.",
    ),
    (
        "shared_authors",
        "bigint",
        "Authors of the abstract also on the work, matched by family name and first initial.",
    ),
    ("abstract_authors", "bigint", "Authors of the abstract's record, by family name and first initial."),
    ("shared_author_share", "double", "shared_authors over abstract_authors, from 0 to 1."),
    (
        "first_author_same",
        "boolean",
        "True where the abstract's first author is also the work's first author.",
    ),
    ("is_retracted", "boolean", "True where OpenAlex marks the work retracted; empty means unknown."),
    (
        "likely",
        "boolean",
        "True where the work passes the maintainer's rule: a likely follow-on paper, never a confirmed one. Empty while no settings are given.",
    ),
    ("looked_up_at", "varchar", "When the first author's later works were asked of OpenAlex."),
    ("raw_sha256", "varchar", "SHA-256 of the OpenAlex answer the work was read from."),
    ("retrieved_at", "varchar", "When that answer was read."),
)

# Degrees and suffixes a printed name may carry; they are no part of the family or given name.
_SUFFIX: Final = r"(jr|sr|ii|iii|iv)\.?"
_DEGREE: Final = r"(m\.?d|ph\.?d|d\.?o|m\.?p\.?h|m\.?b\.?b\.?s|mbchb|m\.?sc?|b\.?sc?|pharm\.?d|dr\.?p\.?h|d\.?v\.?m|r\.?n|facp|fidsa)\.?"
# A printed name without its degrees and suffixes: any after a comma, and after a space a suffix, or an
# unmistakable degree where a given and a family name still stand before it.
PRINTED: Final = (
    r"regexp_replace(regexp_replace(regexp_replace(trim(coalesce(one.raw_author_name, '')), "
    rf"'(\s*,\s*({_DEGREE}|{_SUFFIX}))+\s*$', '', 'i'), '\s+{_SUFFIX}$', '', 'i'), "
    r"'^(\S+\s+.*\S)\s+(MD|M\.D\.|PhD|Ph\.D\.|MPH|MBBS|PharmD|DrPH)$', '\1')"
)
# The last word of the family name, a space, and the first initial. Takes the column ``printed``. A name it can't be
# read from (one word, a family name of one letter, no initial) has no key, rather than a wrong one.
_KEYED: Final = r"""case
      when contains(printed, ',') then
        regexp_extract(strip_accents(lower(trim(split_part(printed, ',', 1)))), '([^ ]+)$', 1)
        || ' ' || left(strip_accents(lower(trim(split_part(printed, ',', 2)))), 1)
      when regexp_full_match(printed, '.*\S\s+[A-Z]{1,2}') then
        regexp_extract(strip_accents(lower(printed)), '([^ ]+)\s+[a-z]{1,2}$', 1)
        || ' ' || left(regexp_extract(strip_accents(lower(printed)), '([^ ]+)$', 1), 1)
      else
        regexp_extract(strip_accents(lower(printed)), '([^ ]+)$', 1) || ' ' || left(strip_accents(lower(printed)), 1)
    end"""
NAME_KEY: Final = (
    rf"case when regexp_full_match(printed, '.*\S[\s,]+\S.*') then "
    rf"nullif(case when regexp_full_match({_KEYED}, '[^ 0-9.]{{2,}} \p{{L}}') then {_KEYED} end, '') end"
)


_CANDIDATES: Final = r"""with works as (
  select
    work_id,
    title,
    type,
    publication_date,
    publication_year,
    is_retracted,
    raw_sha256,
    retrieved_at,
    -- words of three letters or more, without markup or a leading abstract number
    list_distinct(list_filter(
      regexp_split_to_array(
        strip_accents(lower(regexp_replace(
          regexp_replace(coalesce(title, ''), '<[^>]*>', ' ', 'g'), '^\s*([A-Za-z]{1,3}-)?\d+\.\s*', ''
        ))),
        '[^a-z0-9]+'
      ),
      lambda word: length(word) > 2
    )) as words,
    unnest_ready.authors
  from {{ ref('__WORKS__') }}
  cross join lateral (
    select from_json(
      coalesce(authorships, '[]'),
      '[{"author_position": "VARCHAR", "raw_author_name": "VARCHAR", "author": {"id": "VARCHAR"}}]'
    ) as authors
  ) as unnest_ready
),
named as (
  select
    work_id,
    one.author_position as position,
    regexp_extract(one.author.id, '(A[0-9]+)$', 1) as author_key,
    _PRINTED__ as printed
  from (select work_id, unnest(authors) as one from works)
),
-- family name and first initial, from "Family, Given", "Given Family" or "Family AB"
people as (
  select
    work_id,
    position,
    author_key,
    __NAME_KEY__ as name_key
  from named
),
looked as (
  select asked_id, retrieved_at as looked_up_at, unnest(json_extract_string(work_ids, '$[*]')) as work_id
  from {{ ref('__LOOKUPS__') }}
),
-- Only abstracts are looked up by DOI (case reports by PMID).
abstracts as (select distinct work_id from looked where starts_with(asked_id, 'doi:')),
pairs as (
  select distinct
    abstracts.work_id as abstract_work_id,
    later.work_id,
    later.looked_up_at,
    first_author.author_key as abstract_first_author,
    first_author.name_key as abstract_first_name
  from abstracts
  join works as abstract on abstract.work_id = abstracts.work_id
  join people as first_author on first_author.work_id = abstract.work_id and first_author.position = 'first'
  join looked as later
    on later.asked_id = 'author:' || first_author.author_key || '@' || cast(abstract.publication_year as varchar)
  join works as paper on paper.work_id = later.work_id
  where later.work_id not in (select work_id from abstracts)
    and coalesce(paper.type, '') <> 'conference-abstract'
),
authors_shared as (
  select
    pairs.abstract_work_id,
    pairs.work_id,
    count(distinct mine.name_key) as abstract_authors,
    count(distinct mine.name_key) filter (where theirs.name_key is not null) as shared_authors
  from pairs
  join people as mine on mine.work_id = pairs.abstract_work_id
  left join people as theirs on theirs.work_id = pairs.work_id and theirs.name_key = mine.name_key
  group by all
),
scored as (
  select
    pairs.abstract_work_id,
    pairs.work_id,
    abstract.title as abstract_title,
    paper.title,
    abstract.publication_date as abstract_date,
    paper.publication_date,
    date_diff('day', abstract.publication_date, paper.publication_date) as days_after_abstract,
    coalesce(
      len(list_intersect(abstract.words, paper.words))
      / nullif(len(list_distinct(list_concat(abstract.words, paper.words))), 0),
      0
    ) as title_overlap,
    authors_shared.shared_authors,
    authors_shared.abstract_authors,
    coalesce(authors_shared.shared_authors / nullif(authors_shared.abstract_authors, 0), 0) as shared_author_share,
    exists (
      select 1 from people as lead
      where lead.work_id = pairs.work_id
        and lead.position = 'first'
        and (lead.author_key = pairs.abstract_first_author or lead.name_key = pairs.abstract_first_name)
    ) as first_author_same,
    paper.is_retracted,
    pairs.looked_up_at,
    paper.raw_sha256,
    paper.retrieved_at
  from pairs
  join works as abstract on abstract.work_id = pairs.abstract_work_id
  join works as paper on paper.work_id = pairs.work_id
  join authors_shared
    on authors_shared.abstract_work_id = pairs.abstract_work_id and authors_shared.work_id = pairs.work_id
)
select
  scored.*,
  -- Empty while the maintainer has given no settings. Where a date is missing: false if another test fails, else
  -- empty.
  case
    when settings.days_after is not null then
      scored.first_author_same
      and scored.days_after_abstract between -settings.days_before and settings.days_after
      and scored.title_overlap >= settings.min_title_overlap
      and scored.shared_author_share >= settings.min_shared_authors
  end as likely
from scored
left join {{ source('control_plane', 'openalex_match') }} as settings on true
"""


def candidates_sql(works: str, lookups: str) -> str:
    """Every later work of an abstract's first author, scored against the abstract by fixed rules over the two
    intermediate models named; none is removed for a low score, and no model reads or judges a title (hard rule 9)."""
    filled = _CANDIDATES.replace("_PRINTED__", PRINTED).replace("__NAME_KEY__", NAME_KEY)
    return filled.replace("__WORKS__", works).replace("__LOOKUPS__", lookups)


# The mart a search for prior work is to read (contracts/models/fct_openalex_followups): one row per record.
_FOLLOWUPS: Final = r"""with looked as (
  select asked_id, work_ids, retrieved_at, source_url, raw_sha256, coalesce(not_settled, '') as not_settled
  from {{ ref('__LOOKUPS__') }}
),
records as (select * from looked where not starts_with(asked_id, 'author:')),
held as (
  select records.asked_id, unnest(json_extract_string(records.work_ids, '$[*]')) as work_id
  from records
),
works as (
  select work_id, id, doi, title, authorships, source_url, raw_sha256, retrieved_at,
    try_cast(publication_date as date) as publication_date,
    try_cast(publication_year as bigint) as publication_year,
    try_cast(cited_by_count as bigint) as cited_by_count
  from {{ ref('__WORKS__') }}
),
cited as (
  select held.asked_id, max(works.cited_by_count) as cited_by_count,
    arg_max(works.retrieved_at, works.cited_by_count) as cited_by_read_at,
    min(works.publication_year) as publication_year
  from held left join works using (work_id)
  group by held.asked_id
),
-- The first author of each of a record's works, and the walk of that author's later works from that year.
walks as (
  select
    held.asked_id,
    walk.asked_id is not null and walk.not_settled = '' as settled,
    walk.retrieved_at as walked_at,
    walk.source_url as walk_url,
    walk.raw_sha256 as walk_sha256
  from held
  left join works using (work_id)
  left join looked as walk
    on walk.asked_id = 'author:' || regexp_extract(
         list_filter(
           from_json(coalesce(works.authorships, '[]'),
                     '[{"author_position": "VARCHAR", "author": {"id": "VARCHAR"}}]'),
           lambda one: one.author_position = 'first'
         )[1].author.id, '(A[0-9]+)$', 1
       ) || '@' || cast(works.publication_year as varchar)
),
settled as (
  select asked_id, bool_and(settled) as walk_settled, min(walked_at) as walked_at,
    arg_min(walk_url, walked_at) as walk_url, arg_min(walk_sha256, walked_at) as walk_sha256
  from walks
  group by asked_id
),
best as (
  select held.asked_id, candidate.*
  from held
  join {{ ref('__CANDIDATES__') }} as candidate on candidate.abstract_work_id = held.work_id
  where candidate.likely and starts_with(held.asked_id, 'doi:')
    and exists (select 1 from {{ source('control_plane', 'openalex_match') }})
  qualify row_number() over (
    partition by held.asked_id
    order by coalesce(candidate.is_retracted, false), candidate.title_overlap desc,
      candidate.shared_author_share desc, candidate.work_id
  ) = 1
),
-- Records the rule couldn't judge: a work with no title, one with no readable author name, or a candidate left
-- undecided (a date is missing). Nothing found is never said of these.
unjudged as (
  select distinct held.asked_id
  from held
  left join works using (work_id)
  left join {{ ref('__CANDIDATES__') }} as candidate on candidate.abstract_work_id = held.work_id
  where trim(coalesce(works.title, '')) = ''
    or (candidate.work_id is not null and (candidate.likely is null or candidate.abstract_authors = 0))
),
-- Whether the maintainer has given thresholds: without them nothing is said about a later paper.
rules as (select count(*) > 0 as given from {{ source('control_plane', 'openalex_match') }})
select
  records.asked_id,
  cited.publication_year,
  cited.cited_by_count,
  coalesce(settled.walk_settled, false) as checked_fully,
  case
    when not rules.given or not starts_with(records.asked_id, 'doi:') then null
    when best.work_id is not null then 'found'
    when settled.walk_settled and records.not_settled = '' and unjudged.asked_id is null then 'none'
    else 'not settled'
  end as later_status,
  case
    when later_status is distinct from 'not settled' then null
    when records.not_settled <> '' then 'The lookup of the abstract''s own record couldn''t be completed.'
    when settled.asked_id is null then 'OpenAlex has no record of the abstract to start from.'
    when unjudged.asked_id is not null then
      'The abstract or a candidate couldn''t be judged: a date, title or author name is missing.'
    else 'The later papers of a first author couldn''t be looked up in full.'
  end as later_reason,
  best.work_id as later_work_id,
  best.title as later_title,
  coalesce(later.doi, later.id) as later_url,
  best.publication_date as later_date,
  later.cited_by_count as later_cited_by,
  case when best.work_id is not null then
    'Likely follow-on paper, matched by rule and not confirmed: same first author; '
    || best.shared_authors || ' of the abstract''s ' || best.abstract_authors || ' authors; '
    || cast(round(best.title_overlap * 100) as bigint) || '% of title words in common; dated '
    || case when best.days_after_abstract >= 0 then best.days_after_abstract || ' days after'
         else -best.days_after_abstract || ' days before' end
    || ' the abstract''s record.'
    || case when best.is_retracted then ' OpenAlex marks this paper retracted.' else '' end
  end as later_basis,
  cited.cited_by_read_at,
  -- What a found or none row rests on: the answer holding the paper, or the walk that found nothing.
  case
    when later_status = 'found' then best.looked_up_at
    when later_status is not null then settled.walked_at
  end as later_checked_at,
  case
    when later_status = 'found' then later.source_url
    when later_status is not null then settled.walk_url
  end as later_source_url,
  case
    when later_status = 'found' then later.raw_sha256
    when later_status is not null then settled.walk_sha256
  end as later_raw_sha256,
  records.retrieved_at,
  records.source_url,
  records.raw_sha256
from records
cross join rules
left join cited using (asked_id)
left join settled using (asked_id)
left join best using (asked_id)
left join unjudged using (asked_id)
left join works as later on later.work_id = best.work_id
"""


def followups_sql(works: str, lookups: str, candidates: str) -> str:
    """One row per record looked up: its citation count and, for an abstract, the likely follow-on paper or that
    none was found, from the works, the lookups and the candidates models named."""
    filled = _FOLLOWUPS.replace("__WORKS__", works).replace("__LOOKUPS__", lookups)
    return filled.replace("__CANDIDATES__", candidates)
