"""The HTML reader (adapters.html): what an element's text says, and how a page's bytes are decoded."""

from __future__ import annotations

import pytest

from health_data_registry.adapters.extensions.block_text import lines
from health_data_registry.adapters.html import parse_html, select

RAISED = [
    ("10<sup>5</sup> copies/mL", "10^5 copies/mL"),
    ("123<sup>1</sup>", "123^1"),
    ("10<sup>-5</sup>", "10^-5"),
    ("10<sup>+5</sup>", "10^+5"),
    ("10<sup>&minus;5</sup>", "10^\u22125"),
    ("10<sup>&ndash;5</sup>", "10^\u20135"),
    ("<b><i>10</i></b><sup><a href='#f'>5</a></sup>", "10^5"),
    ("10<sup><span>-</span><span>5</span></sup>", "10^-5"),
    ("1,000<sup>1,2</sup>", "1,000^1,2"),
]
# every other superscript and every subscript reads as before: labels and headers are declared as sourceFields
AS_BEFORE = [
    ("Season<sup>\u2020</sup>", "Season\u2020"),
    ("Rate<sup>2</sup>", "Rate2"),
    ("CD4<sup>+</sup> count", "CD4+ count"),
    ("the 1<sup>st</sup> week", "the 1st week"),
    ("123 <sup>1</sup>", "123 1"),
    ("123<sup> 1</sup>", "123 1"),
    ("123\n<sup>1</sup>", "123 1"),
    ("123&nbsp;<sup>1</sup>", "123 1"),
    ("123<br><sup>1</sup>", "123 1"),
    ("H<sub>2</sub>O and 5<sub>2</sub>", "H2O and 52"),
    ("45%<sup>2</sup>", "45%2"),
]


@pytest.mark.parametrize(("markup", "shown"), RAISED + AS_BEFORE)
def test_a_number_raised_against_a_number_never_runs_into_it(markup: str, shown: str) -> None:
    (cell,) = select(parse_html(f"<table><tr><td>{markup}</td></tr></table>"), "td")
    assert cell.text() == shown
    assert lines(cell).replace("\n", " ") == shown


def _paragraph(content: bytes) -> str:
    (p,) = select(parse_html(content), "p")
    return p.text()


WORDS = "Caf\u00e9 \u2013 5 \u00b5g"
PAGE = f"<p>{WORDS}</p>"


@pytest.mark.parametrize(
    "content",
    [
        b'<meta charset="windows-1252">' + PAGE.encode("cp1252"),
        b"<META CHARSET=ISO-8859-1>" + PAGE.encode("cp1252"),  # as browsers read it: \x96 is a dash
        b'<meta http-equiv="Content-Type" content="text/html; charset=windows-1252">' + PAGE.encode("cp1252"),
        b'<meta charset="us-ascii">' + PAGE.encode("cp1252"),
        b'<meta charset="windows-1252">' + PAGE.encode("utf-8"),  # valid UTF-8 wins over what it declares
        PAGE.encode("utf-8-sig"),
        PAGE.encode("utf-16"),
    ],
)
def test_a_page_is_decoded_as_it_is_written(content: bytes) -> None:
    assert _paragraph(content) == WORDS


@pytest.mark.parametrize(
    "head",
    [
        b"",
        b'<meta charset="no-such-set">',
        b'<meta charset="rot13">',
        b'<meta charset="idna">',
        b'<meta charset="unicode_escape">',
        b'<meta charset="utf-16">',
        b'<meta charset="u7">',
        b'<meta charset="unicode-1-1-utf-7">',
        b'<meta charset="u32">',
        b'<meta charset="iso-8859-12">',
        b" " * 1024 + b'<meta charset="windows-1252">',
    ],
)
def test_a_page_with_no_usable_declaration_reads_as_utf8_with_replacements(head: bytes) -> None:
    assert _paragraph(head + b"<p>Caf\xe9</p>") == "Caf\ufffd"


def test_a_windows_label_python_knows_by_another_name_is_read() -> None:
    assert _paragraph(b'<meta charset="windows-874"><p>' + "ไทย".encode("cp874") + b"</p>") == "ไทย"
