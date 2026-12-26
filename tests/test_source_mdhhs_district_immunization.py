"""MDHHS's legislative district dashboards' Immunizations tabs (mdhhs_senate_district_immunization,
mdhhs_house_district_immunization) through the real catalog and tools, read from a private store of made-up rows
(hard rule 5; the terms forbid copying)."""

from __future__ import annotations

from typing import Any

import pytest

from health_data_registry import private, tools
from health_data_registry.adapters.tableau import view_url
from health_data_registry.query import Engine
from health_data_registry.registry import load_registry
from tests.adapters.helpers import fetch_of
from tests.mdhhs_pdf_helpers import ROOT, fixture_records, quality_of

SENATE, HOUSE = "mdhhs_senate_district_immunization", "mdhhs_house_district_immunization"
MMR = "Measles, Mumps, and Rubella (MMR) Vaccination"


@pytest.fixture(scope="module")
def districts(tmp_path_factory: pytest.TempPathFactory) -> Engine:
    reg, lake = load_registry(ROOT), tmp_path_factory.mktemp("lake")
    for source in (SENATE, HOUSE):
        records = [
            {k: v for k, v in r.items() if not k.startswith("hdr_")} for r in fixture_records(source)
        ]  # the store adds the read dates itself
        private.write_history(
            lake, reg.get(source), records, [fetch_of("https://example.invalid/made-up", b"made up")]
        )
    return Engine(registry=reg, lake=lake, hub=None, fetch_at_run_time=False)


def _asked(eng: Engine, condition: str, location: str) -> dict[str, Any]:
    out = tools.get_series(eng.registry, eng, condition=condition, locations=[location], fmt="json")
    assert isinstance(out, dict)
    return out


def _rows(eng: Engine, condition: str, location: str) -> list[dict[str, Any]]:
    out = _asked(eng, condition, location)
    return [dict(zip(out["columns"], r, strict=True)) for r in out["rows"]]


@pytest.mark.parametrize(
    ("asked", "said", "source"),
    [
        ("Senate District 3", "Senate District 3", SENATE),
        ("Michigan Senate District 3", "Senate District 3", SENATE),
        ("House District 3", "House District 3", HOUSE),
    ],
)
def test_a_district_is_answered_by_its_chamber_and_number(
    districts: Engine, asked: str, said: str, source: str
) -> None:
    (row,) = _rows(districts, MMR, asked)
    assert (row["location"], row["source_id"]) == (said, source)
    assert row["value"] is not None


@pytest.mark.parametrize("place", ["Michigan", "Wayne County, Michigan"])
def test_a_district_figure_is_never_given_for_the_state_or_a_county(districts: Engine, place: str) -> None:
    assert not _asked(districts, MMR, place).get("rows")


def test_a_figure_the_dashboard_does_not_show_keeps_its_words(districts: Engine) -> None:
    (row,) = _rows(districts, "Varicella Vaccination", "Senate District 3")
    assert row["value"] is None and row["flag"] == "Not Displayed"


def test_the_checks_pass_on_the_fixture_and_fail_on_a_repeat_a_missing_district_or_a_percent_over_100(
    districts: Engine,
) -> None:
    records = fixture_records(SENATE)
    good = quality_of(districts, SENATE, records)
    assert not good.rule_errors and [r["test"] for r in good.results if r["status"] != "pass"] == []
    over = {**records[0], "MAX(value (Sen!MCIR)) (alias)": "101.00"}
    broken = [*records[1:], records[1], over]
    failed = {r["test"] for r in quality_of(districts, SENATE, broken).results if r["status"] != "pass"}
    assert any("percent_in_range" in t for t in failed)
    assert any("one_row_per_district" in t for t in failed)
    short = quality_of(districts, SENATE, records[1:])
    assert any("every_district_once" in r["test"] for r in short.results if r["status"] != "pass")


def test_a_filter_value_with_commas_is_asked_as_one_value() -> None:
    entry = load_registry(ROOT).get(SENATE).entry
    url = view_url(entry, "Immunizations", {"Vaccine Name": MMR})
    assert "Measles%5C%2C%20Mumps%5C%2C%20and%20Rubella" in url


def test_the_two_chambers_read_every_vaccine_and_status() -> None:
    for source in (SENATE, HOUSE):
        (view,) = load_registry(ROOT).get(source).entry.source.tableau.views
        assert [len(v) for v in view.filters.values()] == [2, 3]
