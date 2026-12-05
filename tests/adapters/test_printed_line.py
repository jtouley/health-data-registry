"""printed_line: facts a document prints once on a line of its own, read by the catalog's patterns."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from health_data_registry.adapters.extensions import ExtensionLayoutRefused, check_uses
from health_data_registry.adapters.extensions.printed_line import Args, parse
from health_data_registry.source_config import ExtensionUse

TITLE = r"Table 2[a-t]\. Annual reported cases.*, ((?:19|20)\d\d)"
TEXT = (
    b"Nationally Notifiable Infectious Diseases\n"
    b"Table 2p. Annual reported cases* of notifiable diseases, 2023\n"
    b"Reporting Area Shigellosis\n"
    b"Table 2p. Annual reported cases* of notifiable diseases, 2023\n"  # the title repeated on page 2
)


def test_a_printed_fact_is_read_as_printed_from_its_one_line() -> None:
    assert parse(Args(fields={"table_year": TITLE}), TEXT, "u") == [{"table_year": "2023"}]


@pytest.mark.parametrize(
    ("text", "match"),
    [
        (b"no title here\n", "no line"),
        (TEXT + b"Table 2q. Annual reported cases* of notifiable diseases, 2022\n", "not one value"),
    ],
)
def test_a_fact_missing_or_printed_two_ways_is_refused(text: bytes, match: str) -> None:
    with pytest.raises(ExtensionLayoutRefused, match=match):
        parse(Args(fields={"table_year": TITLE}), text, "u")


@pytest.mark.parametrize(
    "fields",
    [{}, {"table_year": "(a)(b)"}, {"table_year": "no group"}, {" ": "(a)"}, {"table_year": "(?<=x)(a)"},
     # a field name is written as an extension name is, so it can't pass for a printed label or carry a control character
     {" Reporting Area": "(a)"}, {"reporting area": "(a)"}, {"table_year\n": "(a)"}],
)  # fmt: skip
def test_arguments_are_checked_when_the_catalog_loads(fields: dict[str, str]) -> None:
    with pytest.raises(ValidationError):
        Args(fields=fields)


def test_it_runs_at_the_parse_hook_of_pdf_table() -> None:
    check_uses(
        "pdf_table", [ExtensionUse(name="printed_line", hook="parse", args={"fields": {"table_year": TITLE}})]
    )
