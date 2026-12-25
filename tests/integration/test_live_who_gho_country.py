"""Live contract test for who_gho_country (WHO GHO COUNTRY dimension). WHO data is never stored."""

from __future__ import annotations

from typing import Any

import pytest

from tests.integration import _live

pytestmark = pytest.mark.network
DS = "who_gho_country"


@pytest.fixture(scope="module")
def country_rows() -> list[dict[str, Any]]:
    cat, con, _sem = _live.load(DS)
    body = _live.get_json(cat, cat["source"]["api_url"])
    rows = list(body["value"])
    served = {k for row in rows for k in row}
    _live.check_structure(con, rows, served)
    return rows


def test_country_dimension_row_count(country_rows: list[dict[str, Any]]) -> None:
    assert len(country_rows) == 234


def test_georgia_is_the_country_not_the_us_state(country_rows: list[dict[str, Any]]) -> None:
    by_code = {row["Code"]: row for row in country_rows}
    assert by_code["GEO"]["Title"] == "Georgia"
    assert by_code["USA"]["Title"] == "United States of America"
