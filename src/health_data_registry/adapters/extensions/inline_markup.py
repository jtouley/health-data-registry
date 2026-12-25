"""inline_markup (hook staging): text columns kept as sent, with their inline markup, read as plain text.

A bibliographic API sends a title or an abstract with its markup (HTML or JATS tags, escapes). The raw layer keeps that
text as sent; this step reads each named column as plain text, in place, for the server's read and the dbt staging
model alike. ``plain_sql`` is the one definition: the harvest runs the same SQL on the text its word rules read
(adapters.doi_abstracts.plain), so a tag and a search see the text the reader sees.

- A superscript is written after ``^``, so 10<sup>5</sup> is 10^5, never "10 5" or "105": in brackets when it has
  spaces, and with a space before a digit written straight after it. A footnote mark reads the same way (Smith^1);
  ordinals and trademark signs have no ``^``.
- A subscript, like any other markup, leaves a space (HIV 1, bla NDM-1), so its word is still found by a search.
- A comparison is text, not a tag: "age <5 and >65" and "values <LOD and p>5" are kept.

Text already plain (rows stored before the markup was kept) reads as it did.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Final

from pydantic import Field

from health_data_registry.adapters.extensions import Extension, ExtensionLayoutRefused, StagingStep, register
from health_data_registry.source_config import Strict

# A whole tag: a name and quoted attributes, or a comment. "<LOD and p>" and "age <5 and >65" are text, never a tag.
TAG: Final = r"<(?:/?[A-Za-z][\w:.-]*(?:\s+[\w:.-]+\s*=\s*(?:\"[^\"]*\"|'[^']*'))*\s*/?|[!?][^>]*)>"
_SUP: Final = r"<(?:jats:)?sup(?:\s[^<>]*)?>"
_SUP_END: Final = r"</(?:jats:)?sup\s*>"
_INLINE: Final = r"(?:</?(?:jats:)?(?:italic|bold|em|strong|i|b)\s*>)+"
# Superscripts that read as part of their word: ordinals and trademark signs, as characters or as escapes.
_NOT_POWERS: Final = (
    "st|nd|rd|th|tm|\u00ae|\u2122|\u00a9|&(?:reg|trade|copy|#174|#8482|#169|#xae|#x2122|#xa9);"
)
# (pattern, replacement), in order; every pattern matches in any case.
_SCRIPTS: Final = (
    (r"</(?:jats:)?sub\s*>(\w)", r" \1"),  # a closing subscript leaves no space before "," or "-carrying"
    (r"</(?:jats:)?sub\s*>", ""),
    (r"<(?:jats:)?sub(?:\s[^<>]*)?/?>", " "),
    (r"<(?:jats:)?sup(?:\s[^<>]*)?/>", ""),
    (
        f"{_INLINE}({_SUP})",
        r"\1",
    ),  # an inline tag beside a superscript goes with it: <i>R</i><sup>2</sup> is R^2
    (f"({_SUP}){_INLINE}", r"\1"),
    (f"{_INLINE}({_SUP_END})", r"\1"),
    (f"({_SUP})\\s+", r" \1"),
    (f"\\s+({_SUP_END})", r"\1 "),
    (f"{_SUP}({_NOT_POWERS}){_SUP_END}", r"\1"),
    (f"{_SUP}{_SUP_END}", ""),
    (f"{_SUP}([^<]*\\s[^<]*){_SUP_END}", r"^(\1)"),
    (f"{_SUP_END}(\\d)", r" \1"),
    (_SUP_END, ""),
    (_SUP, "^"),
    (TAG, " "),
)
_NUMERIC: Final = "&#(?:[xX][0-9a-fA-F]{1,5}|[0-9]{1,6});"
# XML's escapes, and the few HTML ones a title or abstract carries; "&amp;" last, so an escaped escape stays text.
_NAMED: Final = (
    ("&lt;", "<"), ("&gt;", ">"), ("&quot;", '"'), ("&apos;", "'"), ("&nbsp;", " "), ("&reg;", "\u00ae"),
    ("&trade;", "\u2122"), ("&copy;", "\u00a9"), ("&amp;", "&"),
)  # fmt: skip


def _lit(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def plain_sql(value: str) -> str:
    """The SQL reading one text expression as plain text; NULL when nothing is left."""
    text = value
    for pattern, new in _SCRIPTS:
        text = f"regexp_replace({text}, {_lit(pattern)}, {_lit(new)}, 'gi')"
    code = (
        "CASE WHEN x[3] IN ('x', 'X') THEN CAST('0x' || x[4:-2] AS INTEGER) ELSE CAST(x[3:-2] AS INTEGER) END"
    )
    chars = f"list_transform(regexp_extract_all(t, {_lit(_NUMERIC)}), lambda x: chr({code}))"
    parts = f"string_split_regex(t, {_lit(_NUMERIC)})"
    # The text between the escapes, each followed by its character: one more piece of text than escapes.
    decoded = (
        f"list_transform([{text}], lambda t: CASE WHEN contains(t, '&#') THEN "
        f"array_to_string(list_transform(list_zip({parts}, {chars}), lambda p: p[1] || coalesce(p[2], '')), '') "
        "ELSE t END)[1]"
    )
    for escape, char in _NAMED:
        decoded = f"replace({decoded}, {_lit(escape)}, {_lit(char)})"
    return f"nullif(trim(regexp_replace({decoded}, '[\\s\\p{{Z}}]+', ' ', 'g')), '')"


class Args(Strict):
    """The text columns read as plain text."""

    columns: tuple[str, ...] = Field(min_length=1)


def staging(args: Args, relation: str, fields: Iterable[str]) -> StagingStep:
    names = list(fields)
    if missing := sorted(set(args.columns) - set(names)):
        raise ExtensionLayoutRefused(f"the records lack {', '.join(missing)}")
    quoted = ['"' + c.replace('"', '""') + '"' for c in args.columns]
    made = ", ".join(f"{plain_sql(q)} AS {q}" for q in quoted)
    # Trusted SQL: this module's own, over quoted column names; every other column is handed on unchanged.
    return StagingStep(
        " ".join(("(SELECT * REPLACE (" + made + ")", "FROM", relation + ")")), tuple(names), 1
    )


def explain_input(args: Args, field: str) -> tuple[str, str] | None:
    return (
        (field, "kept as sent, markup included; staging reads it as plain text")
        if field in args.columns
        else None
    )


register(
    Extension(
        name="inline_markup",
        hook="staging",
        args_model=Args,
        run=staging,
        summary="text kept as sent, with its markup, read as plain text; a superscript is written after ^",
        input_fields=lambda args: args.columns,
        explain_input=explain_input,
    )
)
