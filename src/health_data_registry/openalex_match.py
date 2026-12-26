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
    min_title_overlap: float = Field(ge=0, le=1, allow_inf_nan=False)
    min_shared_authors: float = Field(ge=0, le=1, allow_inf_nan=False)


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
    strip_accents(lower(trim(one.raw_author_name))) as name
  from (select work_id, unnest(authors) as one from works)
),
-- family name and first initial, from "Family, Given" or "Given Family"
people as (
  select
    work_id,
    position,
    author_key,
    case
      when contains(name, ',') then trim(split_part(name, ',', 1)) || ' ' || left(trim(split_part(name, ',', 2)), 1)
      else regexp_extract(name, '([^ ]+)$', 1) || ' ' || left(name, 1)
    end as name_key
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
  -- Empty while the maintainer has given no settings, and where a date is missing.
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
    return _CANDIDATES.replace("__WORKS__", works).replace("__LOOKUPS__", lookups)
