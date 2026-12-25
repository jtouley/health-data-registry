"""CDC NWSS wastewater sample tables for measles, influenza A(H5) and mpox (data.cdc.gov akvg-8vrb, mtpu-urpp,
xpxn-rzgz) through the real catalog, on the made-up records of their transform fixtures.

The tables hold some rows under non-commercial terms, so each source is read live and never stored.
"""

from __future__ import annotations

from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

from health_data_registry import analysis, tools
from tests.fixture_lake_helpers import fixture_records, live_engine, registry, series, suggested
from tests.release_blockers_helpers import rows

SOURCES = {
    "cdc_nwss_measles": ("measles wastewater", "measles in wastewater in Michigan"),
    "cdc_nwss_h5": ("H5 wastewater", "H5 in wastewater in Michigan"),
    "cdc_nwss_mpox": ("mpox wastewater", "mpox in wastewater in Michigan"),
}


@pytest.mark.parametrize("dataset_id", SOURCES)
def test_it_is_never_published_because_some_rows_are_non_commercial(dataset_id: str) -> None:
    entry = registry().get(dataset_id).entry
    assert not entry.licence.redistribution
    assert entry.hosting == "private"


@pytest.mark.parametrize("dataset_id", SOURCES)
def test_a_state_question_lists_each_sample_as_published(tmp_path: Path, dataset_id: str) -> None:
    condition, question = SOURCES[dataset_id]
    engine = live_engine(tmp_path, dataset_id)
    rows = series(engine, condition=condition, locations=["Michigan"], source_id=dataset_id)
    michigan = [
        r for r in fixture_records(dataset_id) if r["state_territory"] == "mi" and r["pcr_target"] != "nvo"
    ]
    assert sorted(r["value"] for r in rows) == sorted(float(r["pcr_target_avg_conc"]) for r in michigan)
    assert all(r["period_status"].startswith("may be revised") for r in rows)
    found = suggested(question, dataset_id)
    assert found is not None and found["can_answer"] != "no", found


def test_a_sample_with_nothing_detected_stays_zero_and_the_terms_are_shown(tmp_path: Path) -> None:
    engine = live_engine(tmp_path, "cdc_nwss_measles")
    out = tools.get_series(
        engine.registry,
        engine,
        condition="measles wastewater",
        locations=["Michigan", "Ohio"],
        source_id="cdc_nwss_measles",
        fmt="json",
    )
    assert sorted(r["value"] for r in rows(out)) == [0.0, 1500.5]
    assert isinstance(out, dict)
    assert any("CC BY-NC 4.0" in n for n in out["notes"]), out["notes"]


@pytest.mark.parametrize("dataset_id", SOURCES)
def test_only_the_states_and_years_asked_are_requested(tmp_path: Path, dataset_id: str) -> None:
    asked: list[str] = []
    engine = live_engine(tmp_path, dataset_id, asked=asked)
    series(
        engine,
        condition=SOURCES[dataset_id][0],
        locations=["Michigan"],
        source_id=dataset_id,
        year_start=2025,
        year_end=2026,
    )
    where = parse_qs(urlsplit(asked[0]).query)["$where"][0]
    assert where == (
        "sample_collect_date >= '2025-01-01' AND sample_collect_date < '2027-01-01' AND state_territory in ('mi')"
    )
    # A read of those years never answers a question about every year.
    series(engine, condition=SOURCES[dataset_id][0], locations=["Michigan"], source_id=dataset_id)
    assert parse_qs(urlsplit(asked[-1]).query)["$where"] == ["state_territory in ('mi')"]


def _mpox_in(tmp_path: Path, locations: list[str]) -> tuple[object, list[str]]:
    """The mpox wastewater series asked for `locations`, and the URLs that read asked for."""
    asked: list[str] = []
    engine = live_engine(tmp_path, "cdc_nwss_mpox", asked=asked)
    out = tools.get_series(
        engine.registry,
        engine,
        condition="mpox wastewater",
        locations=locations,
        source_id="cdc_nwss_mpox",
        fmt="json",
    )
    return out, asked


@pytest.mark.parametrize("locations", [[], ["9001"]])
def test_a_question_naming_no_state_reads_nothing(tmp_path: Path, locations: list[str]) -> None:
    out, asked = _mpox_in(tmp_path, locations)
    assert isinstance(out, dict) and out.get("refused"), out
    assert "names no state" in str(out), out
    assert not asked


def test_a_county_written_with_its_state_reads_that_state_and_says_so(tmp_path: Path) -> None:
    out, asked = _mpox_in(tmp_path, ["Wayne County, Michigan"])
    assert isinstance(out, dict) and out["rows"], out
    assert "these are for Michigan, not the smaller place asked" in " ".join(out["notes"]), out["notes"]
    assert parse_qs(urlsplit(asked[-1]).query)["$where"] == ["state_territory in ('mi')"]


def _samples(*sites: tuple[str, str], days: tuple[str, ...] = ("09-07", "10-05", "11-02", "12-07")) -> list:
    michigan = next(r for r in fixture_records("cdc_nwss_measles") if r["state_territory"] == "mi")
    return [
        {
            **michigan,
            "site": site,
            "pcr_target_units": units,
            "sample_id": f"{site}-{units}-{day}",
            "sample_collect_date": f"2026-{day}",
            "pcr_target_avg_conc": str(100 + n),
        }
        for site, units in sites
        for n, day in enumerate(days)
    ]


def _trend(tmp_path: Path, records: list) -> list[dict]:
    engine = live_engine(tmp_path, "cdc_nwss_measles", records)
    out = analysis.get_trend(
        engine.registry,
        engine,
        condition="Measles in wastewater",
        location="Michigan",
        year_start=2026,
        year_end=2026,
        fmt="json",
    )
    return rows(out)


def test_each_site_and_unit_is_fitted_apart_and_named(tmp_path: Path) -> None:
    """Units never share a line, even where no two samples share a week."""
    sludge = _samples(("9003", "copies/g dry sludge"), days=("09-14", "10-12", "11-09", "11-30"))
    fitted = _trend(tmp_path, _samples(("9001", "copies/l wastewater")) + sludge)
    assert [r["points_used"] for r in fitted] == [4, 4]
    assert "sewershed: 9001" in fitted[0]["condition"] and "copies/l wastewater" in fitted[0]["condition"]
    assert "sewershed: 9003" in fitted[1]["condition"] and "dry sludge" in fitted[1]["condition"]


def test_two_samples_in_one_week_at_one_site_are_never_picked_or_combined(tmp_path: Path) -> None:
    records = _samples(("9001", "copies/l wastewater"), days=("10-05", "10-06", "11-02", "12-07"))
    [row] = _trend(tmp_path, records)
    assert row["change"] is None and "more than one figure for one period" in row["change_is"]
