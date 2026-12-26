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
    "pmid", "article_title", "abstract_parts", "vernacular_title", "other_abstracts", "copyright_information",
    "author_list", "journal_title",
    "medline_pgn", "pub_date", "article_ids", "elocation_ids", "language_list", "publication_type_list",
    "mesh_heading_list", "keyword_list", "comments_corrections_list", "search_year",
)  # fmt: skip
_PAGE: Final = "https://pubmed.ncbi.nlm.nih.gov/"
_RETRACTED_TYPE: Final = "Retracted Publication"
# The RefType of a CommentsCorrections element that says this article was retracted.
_RETRACTION_LINKS: Final = ("RetractionIn", "RetractedandRepublishedIn")


class Args(Strict):
    """No arguments: the elements are PubMed's own."""


# MathML, as PubMed sends it (the tags carry a namespace prefix). Only shapes that can be written in a line without
# changing what they say are rewritten; a formula with any other is not flattened.
_NS: Final = r"(?:[\w-]+:)?"
_LEAF: Final = rf"<{_NS}(?:mi|mn|mo|mtext)(?:\s[^>]*)?>[^<]*</{_NS}(?:mi|mn|mo|mtext)>"
_ATOM: Final = rf"(?:{_LEAF}|<{_NS}mrow[^>]*>\s*{_LEAF}\s*</{_NS}mrow>)"
_ROW: Final = rf"<{_NS}mrow[^>]*>\s*(?:{_LEAF}\s*){{2,}}</{_NS}mrow>"
_TWO: Final = (("msup", "^"), ("msub", "_"), ("mfrac", "/"))
_UNREAD: Final = (
    rf"</{_NS}(?:msup|msub|msubsup|mfrac|msqrt|mroot|mmultiscripts|mover|munder|munderover|mtable|menclose)>"
)
FORMULA: Final = "[formula: read it at the PubMed link]"


def _element(tag: str, *parts: str) -> str:
    return rf"<{_NS}{tag}(?:\s[^>]*)?>\s*" + "".join(rf"({p})\s*" for p in parts) + rf"</{_NS}{tag}>"


def _math(value: str) -> str:
    """``value`` with its MathML powers, indices, fractions and roots written in a line."""
    text = (
        rf"regexp_replace({value}, '<{_NS}annotation(?:-xml)?[\s>].*?</{_NS}annotation(?:-xml)?>', '', 'gs')"
    )
    rules = [(_element(tag, _ATOM, _ATOM), rf"\1{mark}\2") for tag, mark in _TWO]
    # A fraction of several terms would need brackets on both sides; a power or index of several takes them here.
    rules += [(_element(tag, _ATOM, _ROW), rf"\1{mark}(\2)") for tag, mark in _TWO[:2]]
    rules += [(_element("msubsup", _ATOM, _ATOM, _ATOM), r"\1_\2^\3"), (_element("msqrt", _ATOM), r"√\1")]
    for pattern, written in rules:
        text = f"regexp_replace({text}, '{pattern}', '{written}', 'g')"
    whole = rf"<{_NS}math[\s>].*?</{_NS}math>"
    # Almost no record has a formula, and the rewriting is only run on one that does.
    return (
        f"CASE WHEN NOT contains({value}, 'math') THEN {value} WHEN regexp_matches({text}, '{_UNREAD}') "
        f"THEN regexp_replace({text}, '{whole}', '{FORMULA}', 'gs') ELSE {text} END"
    )


def _plain(value: str) -> str:
    """Text with its inline markup removed, XML's five escapes read and runs of space collapsed; NULL for none. A
    superscript is written after ``^``, so 10<sup>5</sup> reads 10^5 and never 105; MathML likewise (_math)."""
    text = f"regexp_replace(regexp_replace({_math(value)}, '<sup( [^>]*)?>', '^', 'g'), '<[^>]*>', '', 'g')"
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
    others = _array(
        "other_abstracts",
        '[{"Type":"VARCHAR","Language":"VARCHAR","CopyrightInformation":"VARCHAR",'
        '"parts":[{"Label":"VARCHAR","text":"VARCHAR"}]}]',
    )
    other = (
        "'[' || CASE WHEN x.Type = 'Publisher' THEN 'Abstract supplied by the publisher' ELSE 'Additional abstract' "
        "END || coalesce(', language: ' || x.Language, '') || '] ' || "
        + _joined("x.parts", part.replace("x.", "y."), " ").replace("lambda x:", "lambda y:")
    )
    main = _joined(abstract, part, "\n")
    others_text = _joined(others, other, "\n")
    title, original = _plain('"article_title"'), _plain('"vernacular_title"')
    return {
        "year": f"coalesce(nullif(regexp_extract({date}, '\\b(1[7-9]\\d\\d|20\\d\\d)\\b', 1), ''), \"search_year\")",
        "title": (
            f"CASE WHEN regexp_full_match({title}, '\\[Not [Aa]vailable\\]\\.?') "
            f"THEN coalesce({original}, {title}) ELSE {title} END"
        ),
        "original_title": original,
        "abstract_text": f"coalesce({main}, {others_text})",
        "other_abstract_text": others_text,
        "copyright_notice": (
            f"coalesce({_plain(chr(34) + 'copyright_information' + chr(34))}, CASE WHEN {main} IS NULL THEN "
            + _plain(
                f"list_filter({others}, lambda x: x.CopyrightInformation IS NOT NULL)[1].CopyrightInformation"
            )
            + " END)"
        ),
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
