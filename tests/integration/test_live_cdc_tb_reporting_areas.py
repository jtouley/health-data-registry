"""Live contract test for cdc_tb_reporting_areas (CDC, Reported Tuberculosis in the United States, 2024; www.cdc.gov).

Fetches the table page at test time through the crawler's own getter, writes nothing to disk, and checks the
contract's structural facts: the caption and header the catalog names, the footnote markers renamedLabels and
partialPlaces read, and the United States row equal to the sum of the 50 states, DC, New York State and New York
City, with the territories outside it.
"""

from __future__ import annotations

import pytest

from health_data_registry.adapters import DOCUMENT_FIELDS, pages
from health_data_registry.crawl import fetcher, shared_robots
from health_data_registry.registry import load_registry

DS = "cdc_tb_reporting_areas"
pytestmark = pytest.mark.network

# The table's footnote 1: not in the U.S. totals.
OUTSIDE_US = {
    "American Samoa",
    "Federated States of Micronesia",
    "Guam",
    "Republic of the Marshall Islands",
    "Northern Mariana Islands",
    "Puerto Rico",
    "Republic of Palau",
    "U.S. Virgin Islands",
}


@pytest.fixture(scope="module")
def table() -> tuple[list[str], list[dict[str, str]]]:
    """The page read the way a refresh reads it: the catalog's own host, over HTTPS, through the polite getter."""
    reg = load_registry()
    entry = reg.get(DS).entry
    got = list(pages(entry, fetcher(reg, None, robots=shared_robots(reg))))
    assert len(got) == 1
    records = [{k: str(v) for k, v in r.items() if k not in DOCUMENT_FIELDS} for r in got[0].records]
    return [k for k in records[0] if k != "table_row"], records


def _int(text: str) -> int:
    return int(text.replace(",", ""))


def test_header_is_the_one_the_pivot_reads(table: tuple[list[str], list[dict[str, str]]]) -> None:
    labels, _records = table
    assert labels == [
        "Reporting area",
        "Cases2023",
        "Cases2024",
        "CasesPercentage change",
        "Incidence rates2023",
        "Incidence rates2024",
        "Incidence ratesPercentage change",
        "Population estimatesJuly 1, 2024",
    ]


def test_us_row_is_the_sum_of_the_states_dc_and_new_york_city(
    table: tuple[list[str], list[dict[str, str]]],
) -> None:
    _labels, records = table
    areas = [r["Reporting area"] for r in records]
    assert areas[0] == "United States1" and "New York State2" in areas and "New York City" in areas
    assert set(areas) >= OUTSIDE_US
    parts = [r for r in records[1:] if r["Reporting area"] and r["Reporting area"] not in OUTSIDE_US]
    assert len(parts) == 52  # 50 states (New York as two rows: New York State and New York City) and DC
    for col in ("Cases2023", "Cases2024", "Population estimatesJuly 1, 2024"):
        assert sum(_int(r[col]) for r in parts) == _int(records[0][col]), col


def test_spacer_rows_are_blank_and_numbered(table: tuple[list[str], list[dict[str, str]]]) -> None:
    _labels, records = table
    blank = [r for r in records if not r["Reporting area"]]
    assert blank and all(not any(v for k, v in r.items() if k != "table_row") for r in blank)
    assert [r["table_row"] for r in records] == [str(i) for i in range(1, len(records) + 1)]


def test_percentage_change_cells_are_numbers_or_empty(table: tuple[list[str], list[dict[str, str]]]) -> None:
    # Staging casts these strictly and the contract declares no missing code for them: printed text here (a dash
    # for an area with no cases in 2023) would refuse the whole load, so it would need a missing code first.
    _labels, records = table
    for col in ("CasesPercentage change", "Incidence ratesPercentage change"):
        odd = [(r["Reporting area"], r[col]) for r in records if r[col].strip() and not _is_number(r[col])]
        assert odd == [], col


def _is_number(text: str) -> bool:
    try:
        float(text.strip())
    except ValueError:
        return False
    return True
