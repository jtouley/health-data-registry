"""Live contract tests for cdc_tb_age_group and cdc_tb_race_ethnicity (CDC, Reported Tuberculosis in the United
States, 2024; www.cdc.gov).

Each fetches its table page at test time through the crawler's own getter, writes nothing to disk, and checks the
contract's structural facts: the header the catalog's column groups name (and no other group), the years printed,
only the codes each contract declares in place of a figure ('--' in the race table, none in the
age table), and every year's groups adding up to CDC's 'Total cases'.
"""

from __future__ import annotations

import pytest

from health_data_registry.adapters import DOCUMENT_FIELDS, pages
from health_data_registry.adapters.extensions import resolved
from health_data_registry.crawl import fetcher, shared_robots
from health_data_registry.registry import load_registry

pytestmark = pytest.mark.network

SOURCES = ["cdc_tb_age_group", "cdc_tb_race_ethnicity"]
# The codes each contract declares in place of a count or rate: the age table declares none (its staging casts
# 'No.' and 'Rate' directly), the race table '--' (data are not available).
CODES = {"cdc_tb_age_group": set(), "cdc_tb_race_ethnicity": {"--"}}


Table = tuple[list[str], list[dict[str, str]], dict[str, list[str | None]], str]


def _table(ds_id: str) -> Table:
    """The page read the way a refresh reads it: the catalog's own host, over HTTPS, through the polite getter."""
    reg = load_registry()
    entry = reg.get(ds_id).entry
    got = list(pages(entry, fetcher(reg, None, robots=shared_robots(reg))))
    assert len(got) == 1
    records = [{k: str(v) for k, v in r.items() if k not in DOCUMENT_FIELDS} for r in got[0].records]
    ((_ext, args),) = resolved(entry.source.extensions, "staging")
    return list(records[0]), records, dict(args.groups), ds_id


@pytest.fixture(scope="module", params=SOURCES)
def table(request: pytest.FixtureRequest) -> Table:
    return _table(str(request.param))


def test_header_is_the_year_and_exactly_the_declared_column_groups(
    table: Table,
) -> None:
    labels, _records, groups, _ds_id = table
    declared = [c for cols in groups.values() for c in cols if c is not None]
    assert labels == ["Year", *declared]


def test_years_are_1993_to_2024(
    table: Table,
) -> None:
    _labels, records, _groups, _ds_id = table
    assert sorted(int(r["Year"]) for r in records) == list(range(1993, 2025))


def test_only_numbers_or_a_declared_code(
    table: Table,
) -> None:
    # Counts and rates are read as numbers, with only the codes the contract declares kept as codes: the race
    # table's '--', and none in the age table, where any text in a count or rate would stop its load.
    labels, records, _groups, ds_id = table
    odd = {
        (r["Year"], c, r[c])
        for r in records
        for c in labels
        if c != "Year"
        and not c.endswith("(%)")
        and r[c] not in CODES[ds_id]
        and not r[c].replace(",", "").replace(".", "").isdigit()
    }
    assert odd == set()


def test_every_year_adds_up_to_total_cases(
    table: Table,
) -> None:
    _labels, records, groups, _ds_id = table
    counts = [cols[0] for key, cols in groups.items() if key != "Total cases"]
    for r in records:
        parts = sum(int(r[c].replace(",", "")) for c in counts if c is not None and r[c] != "--")
        assert parts == int(r["Total cases"].replace(",", "")), r["Year"]
