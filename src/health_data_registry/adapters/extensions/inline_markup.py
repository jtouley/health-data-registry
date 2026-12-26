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

import html
from collections.abc import Iterable
from typing import Final

from pydantic import Field

from health_data_registry.adapters.extensions import Extension, ExtensionLayoutRefused, StagingStep, register
from health_data_registry.source_config import Strict
from health_data_registry.sql_quoting import quote_ident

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
# A character escape. An API may escape its text twice ("p &amp;lt;0.05"), so "&amp;" before one goes with it.
_TWICE: Final = r"&amp;(#?[A-Za-z0-9]+;)"
_ONCE: Final = r"&\1"
_ESCAPE: Final = "&(?:#[xX][0-9a-fA-F]{1,7}|#[0-9]{1,8}|[A-Za-z][A-Za-z0-9]{1,7});"
# HTML's named characters (Latin-1, Greek, maths, dashes and XML's own five); any other name is left as sent.
_NAMES: Final = [
    "AElig",
    "Aacute",
    "Acirc",
    "Agrave",
    "Alpha",
    "Aring",
    "Atilde",
    "Auml",
    "Beta",
    "Ccedil",
    "Chi",
    "Dagger",
    "Delta",
    "ETH",
    "Eacute",
    "Ecirc",
    "Egrave",
    "Epsilon",
    "Eta",
    "Euml",
    "Gamma",
    "Iacute",
    "Icirc",
    "Igrave",
    "Iota",
    "Iuml",
    "Kappa",
    "Lambda",
    "Mu",
    "Ntilde",
    "Nu",
    "OElig",
    "Oacute",
    "Ocirc",
    "Ograve",
    "Omega",
    "Omicron",
    "Oslash",
    "Otilde",
    "Ouml",
    "Phi",
    "Pi",
    "Prime",
    "Psi",
    "Rho",
    "Scaron",
    "Sigma",
    "THORN",
    "Tau",
    "Theta",
    "Uacute",
    "Ucirc",
    "Ugrave",
    "Upsilon",
    "Uuml",
    "Xi",
    "Yacute",
    "Yuml",
    "Zeta",
    "aacute",
    "acirc",
    "acute",
    "aelig",
    "agrave",
    "alefsym",
    "alpha",
    "amp",
    "and",
    "ang",
    "aring",
    "asymp",
    "atilde",
    "auml",
    "bdquo",
    "beta",
    "brvbar",
    "bull",
    "cap",
    "ccedil",
    "cedil",
    "cent",
    "chi",
    "circ",
    "clubs",
    "cong",
    "copy",
    "crarr",
    "cup",
    "curren",
    "dArr",
    "dagger",
    "darr",
    "deg",
    "delta",
    "diams",
    "divide",
    "eacute",
    "ecirc",
    "egrave",
    "empty",
    "emsp",
    "ensp",
    "epsilon",
    "equiv",
    "eta",
    "eth",
    "euml",
    "euro",
    "exist",
    "fnof",
    "forall",
    "frac12",
    "frac14",
    "frac34",
    "frasl",
    "gamma",
    "ge",
    "gt",
    "hArr",
    "harr",
    "hearts",
    "hellip",
    "iacute",
    "icirc",
    "iexcl",
    "igrave",
    "image",
    "infin",
    "int",
    "iota",
    "iquest",
    "isin",
    "iuml",
    "kappa",
    "lArr",
    "lambda",
    "lang",
    "laquo",
    "larr",
    "lceil",
    "ldquo",
    "le",
    "lfloor",
    "lowast",
    "loz",
    "lrm",
    "lsaquo",
    "lsquo",
    "lt",
    "macr",
    "mdash",
    "micro",
    "middot",
    "minus",
    "mu",
    "nabla",
    "nbsp",
    "ndash",
    "ne",
    "ni",
    "not",
    "notin",
    "nsub",
    "ntilde",
    "nu",
    "oacute",
    "ocirc",
    "oelig",
    "ograve",
    "oline",
    "omega",
    "omicron",
    "oplus",
    "or",
    "ordf",
    "ordm",
    "oslash",
    "otilde",
    "otimes",
    "ouml",
    "para",
    "part",
    "permil",
    "perp",
    "phi",
    "pi",
    "piv",
    "plusmn",
    "pound",
    "prime",
    "prod",
    "prop",
    "psi",
    "quot",
    "rArr",
    "radic",
    "rang",
    "raquo",
    "rarr",
    "rceil",
    "rdquo",
    "real",
    "reg",
    "rfloor",
    "rho",
    "rlm",
    "rsaquo",
    "rsquo",
    "sbquo",
    "scaron",
    "sdot",
    "sect",
    "shy",
    "sigma",
    "sigmaf",
    "sim",
    "spades",
    "sub",
    "sube",
    "sum",
    "sup",
    "sup1",
    "sup2",
    "sup3",
    "supe",
    "szlig",
    "tau",
    "there4",
    "theta",
    "thetasym",
    "thinsp",
    "thorn",
    "tilde",
    "times",
    "trade",
    "uArr",
    "uacute",
    "uarr",
    "ucirc",
    "ugrave",
    "uml",
    "upsih",
    "upsilon",
    "uuml",
    "weierp",
    "xi",
    "yacute",
    "yen",
    "yuml",
    "zeta",
    "zwj",
    "zwnj",
    "apos",
]
_NAMED: Final = {name: html.unescape(f"&{name};") for name in _NAMES}
_UNREADABLE: Final = "\ufffd"
# Codes 128 to 159 are read as Windows-1252, as browsers and html.unescape read them.
_WINDOWS: Final = "".join(bytes([c]).decode("cp1252", errors="replace") for c in range(128, 160))


def _lit(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _character(x: str) -> str:
    """The SQL reading one escape (``x``, a whole ``&...;``) as its character."""
    code = f"CASE WHEN {x}[3] IN ('x', 'X') THEN CAST('0x' || {x}[4:-2] AS INTEGER) ELSE CAST({x}[3:-2] AS INTEGER) END"
    # A code that is no character (zero, a surrogate, out of range) reads as U+FFFD: chr() would stop the whole read.
    number = (
        f"list_transform([{code}], lambda n: CASE WHEN n BETWEEN 128 AND 159 THEN {_lit(_WINDOWS)}[n - 127] "
        f"WHEN n = 0 OR n BETWEEN 55296 AND 57343 OR n > 1114111 THEN {_lit(_UNREADABLE)} ELSE chr(n) END)[1]"
    )
    names = f"map(string_split({_lit(' '.join(_NAMED))}, ' '), string_split({_lit(''.join(_NAMED.values()))}, ''))"
    return f"CASE WHEN {x}[2] = '#' THEN {number} ELSE coalesce({names}[{x}[2:-2]], {x}) END"


def plain_sql(value: str) -> str:
    """The SQL reading one text expression as plain text; NULL when nothing is left."""
    text = value
    for pattern, new in _SCRIPTS:
        text = f"regexp_replace({text}, {_lit(pattern)}, {_lit(new)}, 'gi')"
    text = f"regexp_replace({text}, {_lit(_TWICE)}, {_lit(_ONCE)}, 'g')"
    chars = f"list_transform(regexp_extract_all(t, {_lit(_ESCAPE)}), lambda x: {_character('x')})"
    parts = f"string_split_regex(t, {_lit(_ESCAPE)})"
    # The text between the escapes, each followed by its character: one more piece of text than escapes.
    decoded = (
        f"list_transform([{text}], lambda t: CASE WHEN contains(t, '&') THEN "
        f"array_to_string(list_transform(list_zip({parts}, {chars}), lambda p: p[1] || coalesce(p[2], '')), '') "
        "ELSE t END)[1]"
    )
    return f"nullif(trim(regexp_replace({decoded}, '[\\s\\p{{Z}}]+', ' ', 'g')), '')"


class Args(Strict):
    """The text columns read as plain text."""

    columns: tuple[str, ...] = Field(min_length=1)


def staging(args: Args, relation: str, fields: Iterable[str]) -> StagingStep:
    names = list(fields)
    if missing := sorted(set(args.columns) - set(names)):
        raise ExtensionLayoutRefused(f"the records lack {', '.join(missing)}")
    quoted = [quote_ident(c) for c in args.columns]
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
