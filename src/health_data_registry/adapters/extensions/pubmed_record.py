"""pubmed_record (hook staging): the readable columns of a PubMed record, made from its elements kept as sent.

The raw layer keeps what PubMed sent (adapters/eutils.py): a title with its inline markup, and each repeated or nested
element (authors, subject headings, publication types, ...) as JSON. This step adds the columns read and searched:
plain text, names in order, the journal issue's year and date, the article's DOI, its page on PubMed, and
``retracted``, true where PubMed marks the article a retracted publication or links a retraction notice to it. The
same SQL runs in the server's read and in the dbt staging model. Every raw column is handed on unchanged.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Final

from health_data_registry.adapters.extensions import Extension, ExtensionLayoutRefused, StagingStep, register
from health_data_registry.source_config import Strict

# The elements this step reads, under the names the adapter keeps them by. ``search_year`` is metadata the harvest
# adds: the publication year of the search that found the record, used where its date names none.
INPUTS: Final = (
    "pmid", "article_title", "abstract_parts", "copyright_information", "author_list", "journal_title",
    "medline_pgn", "pub_date", "article_ids", "elocation_ids", "language_list", "publication_type_list",
    "mesh_heading_list", "keyword_list", "comments_corrections_list", "search_year",
)  # fmt: skip
_PAGE: Final = "https://pubmed.ncbi.nlm.nih.gov/"
_RETRACTED_TYPE: Final = "Retracted Publication"
# The RefType of a CommentsCorrections element that says this article was retracted.
_RETRACTION_LINKS: Final = ("RetractionIn", "RetractedandRepublishedIn")


class Args(Strict):
    """No arguments: the elements are PubMed's own."""


def _plain(value: str) -> str:
    """Text with its inline markup removed, XML's five escapes read and runs of space collapsed; NULL for none. A
    superscript is written after ``^``, so 10<sup>5</sup> reads 10^5 and never 105."""
    text = f"regexp_replace(regexp_replace({value}, '<sup( [^>]*)?>', '^', 'g'), '<[^>]*>', '', 'g')"
    for escaped, char in (("&lt;", "<"), ("&gt;", ">"), ("&quot;", '"'), ("&apos;", "''"), ("&amp;", "&")):
        text = f"replace({text}, '{escaped}', '{char}')"
    return f"nullif(trim(regexp_replace({text}, '\\s+', ' ', 'g')), '')"


def _array(column: str, shape: str) -> str:
    return f"from_json(\"{column}\", '{shape}')"


def _joined(items: str, each: str, sep: str = "; ") -> str:
    return f"nullif(array_to_string(list_transform({items}, lambda x: {each}), '{sep}'), '')"


def _typed_id(column: str, attribute: str, kind: str) -> str:
    items = _array(column, f'[{{"{attribute}":"VARCHAR","value":"VARCHAR"}}]')
    return f"list_filter({items}, lambda x: x.{attribute} = '{kind}')[1].value"


def _columns() -> dict[str, str]:
    authors = _array(
        "author_list",
        '[{"LastName":"VARCHAR","ForeName":"VARCHAR","Initials":"VARCHAR","Suffix":"VARCHAR",'
        '"CollectiveName":"VARCHAR"}]',
    )
    author = "coalesce(x.CollectiveName, nullif(concat_ws(' ', coalesce(x.ForeName, x.Initials), x.LastName, x.Suffix), ''))"
    abstract = _array("abstract_parts", '[{"Label":"VARCHAR","text":"VARCHAR"}]')
    part = f"CASE WHEN x.Label IS NULL THEN {_plain('x.text')} ELSE x.Label || ': ' || {_plain('x.text')} END"
    mesh = _array("mesh_heading_list", '[{"DescriptorName":"VARCHAR","QualifierName":["VARCHAR"]}]')
    heading = (
        "CASE WHEN len(x.QualifierName) > 0 THEN x.DescriptorName || ' / ' || "
        "array_to_string(x.QualifierName, ', ') ELSE x.DescriptorName END"
    )
    links = _array("comments_corrections_list", '[{"RefType":"VARCHAR","RefSource":"VARCHAR"}]')
    types = _array("publication_type_list", '["VARCHAR"]')
    words = _array("keyword_list", '["VARCHAR"]')
    date = (
        "coalesce(json_extract_string(\"pub_date\", '$.MedlineDate'), nullif(concat_ws(' ', "
        + ", ".join(f"json_extract_string(\"pub_date\", '$.{k}')" for k in ("Year", "Season", "Month", "Day"))
        + "), ''))"
    )
    wanted = ", ".join(f"'{t}'" for t in _RETRACTION_LINKS)
    return {
        "year": f"coalesce(nullif(regexp_extract({date}, '\\b(1[7-9]\\d\\d|20\\d\\d)\\b', 1), ''), \"search_year\")",
        "title": _plain('"article_title"'),
        "abstract_text": _joined(abstract, part, "\n"),
        "copyright_notice": _plain('"copyright_information"'),
        "authors": _joined(authors, _plain(author)),
        "journal": '"journal_title"',
        "pages": '"medline_pgn"',
        "published": date,
        "doi": f"coalesce({_typed_id('article_ids', 'IdType', 'doi')}, {_typed_id('elocation_ids', 'EIdType', 'doi')})",
        "pmcid": _typed_id("article_ids", "IdType", "pmc"),
        "page_url": f"'{_PAGE}' || \"pmid\" || '/'",
        "language": _joined(_array("language_list", '["VARCHAR"]'), "x"),
        "publication_types": _joined(types, "x"),
        "mesh_headings": _joined(mesh, heading),
        "keywords": _joined(words, _plain("x")),
        "corrections": _joined(
            f"list_filter({links}, lambda x: x.RefType <> 'Cites')", "concat_ws(': ', x.RefType, x.RefSource)"
        ),
        "retracted": (
            f"CASE WHEN coalesce(list_contains({types}, '{_RETRACTED_TYPE}'), false) OR "
            f"coalesce(len(list_filter({links}, lambda x: x.RefType IN ({wanted}))) > 0, false) "
            "THEN 'true' ELSE 'false' END"
        ),
    }


def staging(args: Args, relation: str, fields: Iterable[str]) -> StagingStep:
    names = list(fields)
    if missing := sorted(set(INPUTS) - set(names)):
        raise ExtensionLayoutRefused(f"the PubMed records lack {', '.join(missing)}")
    made = _columns()
    # Every raw column is handed on (``*``): the dbt model gives this step only the elements it declares it reads,
    # and the others (volume, issue, the metadata) must still reach staging.
    selected = ", ".join(["*", *(f'{sql} AS "{n}"' for n, sql in made.items())])
    sql = " ".join(
        ("(SELECT", selected, "FROM", relation + ")")
    )  # trusted SQL: this module's own, over named fields
    return StagingStep(sql, (*names, *made), 1)


register(
    Extension(
        name="pubmed_record",
        hook="staging",
        args_model=Args,
        run=staging,
        summary="PubMed's elements, kept as sent, made into the title, authors, date, headings and retraction mark",
        input_fields=lambda args: INPUTS,
    )
)
