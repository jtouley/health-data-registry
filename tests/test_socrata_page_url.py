"""The Socrata page URL: every selected field is quoted, so a field named after a SoQL keyword is read as a field."""

from __future__ import annotations

from urllib.parse import parse_qs, urlsplit

import pytest

from health_data_registry.adapters.socrata import page_url
from health_data_registry.fetch import MAX_URL_LENGTH


def test_selected_fields_are_backtick_quoted_and_pages_keep_their_order() -> None:
    url = page_url(
        "https://data.cdc.gov/resource/abcd-1234.json", limit=10, offset=20, fields=["topic", "group"]
    )
    q = parse_qs(urlsplit(url).query)
    assert q["$select"] == ["`group`,`topic`"]
    assert (q["$order"], q["$limit"], q["$offset"]) == ([":id"], ["10"], ["20"])


def test_no_fields_means_no_select() -> None:
    url = page_url("https://data.cdc.gov/resource/abcd-1234.json?$select=x", limit=5, offset=0)
    assert "$select" not in parse_qs(urlsplit(url).query)


def test_a_backtick_in_a_field_name_is_refused() -> None:
    # The names are backtick-quoted, so one inside a name would end the quote and inject SoQL.
    with pytest.raises(ValueError, match="backtick"):
        page_url("https://data.cdc.gov/resource/abcd-1234.json", limit=5, offset=0, fields=["a`,b"])


def test_a_select_too_long_for_one_link_fetches_every_column_instead() -> None:
    """The fetcher refuses a link over MAX_URL_LENGTH, so a contract reading hundreds of columns gets them all."""
    fields = [f"field_number_{i:04d}_with_a_long_name" for i in range(200)]
    url = page_url("https://data.cdc.gov/resource/abcd-1234.json", limit=10, offset=20, fields=fields)
    q = parse_qs(urlsplit(url).query)
    assert "$select" not in q
    assert (q["$order"], q["$limit"], q["$offset"]) == ([":id"], ["10"], ["20"])
    assert len(url) <= MAX_URL_LENGTH


def test_a_select_that_fits_is_kept() -> None:
    fields = [f"f{i}" for i in range(50)]
    url = page_url("https://data.cdc.gov/resource/abcd-1234.json", limit=10, offset=0, fields=fields)
    assert len(url) <= MAX_URL_LENGTH
    assert parse_qs(urlsplit(url).query)["$select"] == [
        ",".join(f"`f{i}`" for i in sorted(range(50), key=str))
    ]


def test_a_backtick_is_refused_even_when_the_select_would_be_dropped() -> None:
    fields = [f"field_number_{i:04d}_with_a_long_name" for i in range(200)] + ["a`,b"]
    with pytest.raises(ValueError, match="backtick"):
        page_url("https://data.cdc.gov/resource/abcd-1234.json", limit=5, offset=0, fields=fields)
