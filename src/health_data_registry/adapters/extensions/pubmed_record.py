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


# MathML, as PubMed sends it (the tags carry a namespace prefix). The text as sent is kept untouched; only this
# readable copy changes. A few forms whose reading is certain are written in a line; everything else keeps the
# publisher's text with a space between its parts, so two numbers never run together. What is not on these lists is
# said to need checking at the link.
_NS: Final = r"(?:[\w-]+:)?"
_PLAIN_TAGS: Final = ("math", "mrow", "mi", "mn", "mo", "mtext", "mstyle", "mspace")
CHECK_FORMULA: Final = "[formula: check it at the PubMed link]"


def _leaf(tags: str) -> str:
    return rf"<{_NS}(?:{tags})(?:\s[^>]*)?>\s*([^<]*?)\s*</{_NS}(?:{tags})>"


def _atom(tags: str = "mi|mn|mtext") -> str:
    """One leaf, bare or alone in a row; two groups, one of them empty."""
    return rf"(?:{_leaf(tags)}|<{_NS}mrow>\s*{_leaf(tags)}\s*</{_NS}mrow>)"


def _whole(tag: str, *parts: str) -> str:
    # No attribute but a namespace: a fraction with no line, say, is another thing altogether.
    return rf"<{_NS}{tag}(?:\s+xmlns[^>]*)?>\s*" + "".join(rf"{p}\s*" for p in parts) + rf"</{_NS}{tag}>"


def _rules() -> list[tuple[str, str]]:
    signed = rf"<{_NS}mrow>\s*<{_NS}mo>\s*([-+\x{{2212}}])\s*</{_NS}mo>\s*{_leaf('mn')}\s*</{_NS}mrow>"
    base, up = _atom(), _atom()
    return [
        (_whole("msup", base, up), r" \1\2^\3\4 "),
        (_whole("msup", base, signed), r" \1\2^(\3\4) "),
        (_whole("msub", base, up), r" \1\2_\3\4 "),
        # Spaces on both sides: one and a half reads "1 1/2", never "11/2".
        (_whole("mfrac", _atom("mn|mi"), _atom("mn|mi")), r" \1\2/\3\4 "),
        (_whole("msqrt", _atom("mn|mi")), r" \u221a\1\2 "),
    ]


def _math(value: str) -> str:
    """``value`` with its MathML made readable (see above)."""
    hidden = rf"<{_NS}(?:mphantom|annotation|annotation-xml)(?:\s[^>]*)?>.*?</{_NS}(?:mphantom|annotation|annotation-xml)>"
    text = f"regexp_replace({value}, '{hidden}', ' ', 'gs')"
    for pattern, written in _rules():
        written = written.replace("\\u221a", "\u221a")
        text = f"regexp_replace({text}, '{pattern}', '{written}', 'g')"
    plain = ", ".join(f"'{t}'" for t in _PLAIN_TAGS)
    names = rf"<{_NS}(m[a-z]+)[\s/>]"
    unsure = f"len(list_filter(regexp_extract_all({text}, '{names}', 1), lambda n: n NOT IN ({plain}))) > 0"
    said = (
        f"CASE WHEN {unsure} THEN regexp_replace({text}, '(</{_NS}math>)', '\\1 {CHECK_FORMULA}', 'g') "
        f"ELSE {text} END"
    )
    # No space between a formula and the punctuation right after it ("10^5/mL", never "10^5 /mL").
    closing = rf"(?:\s*</{_NS}(?:mrow|mstyle|semantics|math|mi|mn|mo|mtext|mphantom)>)+([.,;:)/%])"
    said = f"regexp_replace({said}, '{closing}', '\\1', 'g')"
    # Every MathML tag left becomes a space. No inline tag PubMed uses outside MathML starts with m.
    tags = rf"</?{_NS}(?:m[a-z]+|semantics)(?:\s[^>]*)?/?>"
    spaced = f"regexp_replace({said}, '{tags}', ' ', 'g')"
    # Almost no record has a formula, and the rewriting is only run on one that does.
    return f"CASE WHEN NOT contains({value}, 'math') THEN {value} ELSE {spaced} END"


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
            f"THEN coalesce({original} || ' [title in the article''s own language]', {title}) ELSE {title} END"
        ),
        "original_title": original,
        "abstract_text": f"coalesce({main}, {others_text})",
        "other_abstract_text": others_text,
        "copyright_notice": (
            f"coalesce({_plain(chr(34) + 'copyright_information' + chr(34))}, CASE WHEN {main} IS NULL THEN "
            # Every other abstract shown brings its own line with it.
            + _joined(
                f"list_filter({others}, lambda x: x.CopyrightInformation IS NOT NULL)",
                _plain("x.CopyrightInformation"),
                " ",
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
        made_from={
            "abstract_text": ("abstract_parts", "other_abstracts"),
            "other_abstract_text": ("other_abstracts",),
        },
    )
)
