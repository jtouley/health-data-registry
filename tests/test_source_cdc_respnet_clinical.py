"""COVID-NET and RSV-NET clinical percents (data.cdc.gov 6jg4-xsqq and 29hc-w46k) through the real catalog, on the
made-up records of their transform fixtures."""

from __future__ import annotations

from pathlib import Path
from urllib.parse import unquote

import pytest

from tests.fixture_lake_helpers import built, registry, series

SOURCES = {"cdc_covidnet_clinical": "COVID-19", "cdc_rsvnet_clinical": "RSV"}


@pytest.mark.parametrize("dataset_id", SOURCES)
def test_the_rows_cdc_respnet_holds_are_not_fetched_again(dataset_id: str) -> None:
    held = unquote(registry().get(dataset_id).entry.source.api_url).split("not in", 1)[1]
    for data_type in (
        "Weekly Rate",
        "Cumulative Rate",
        "In-Hospital Death",
        "Invasive Mechanical Ventilation",
    ):
        assert f"'{data_type}'" in held
    assert "'Monthly Rate'" not in held


@pytest.mark.parametrize("dataset_id", SOURCES)
def test_comorbidities_come_back_item_by_item_and_no_rate_among_them(tmp_path: Path, dataset_id: str) -> None:
    engine, manifest = built(tmp_path, dataset_id)
    assert {r["status"] for r in manifest.quality["results"]} == {"pass"}
    virus = SOURCES[dataset_id]
    rows = series(engine, condition=f"{virus} comorbidities", source_id=dataset_id)
    seasons = [r for r in rows if "by season" in r["condition"]]
    assert sorted(r["value"] for r in seasons) == [12.5, 14.0, 31.0]
    assert 212.4 not in {
        r["value"] for r in rows
    }  # the monthly rate row is kept, and never read as a percent
    assert all(r["period_status"].startswith("provisional") for r in rows)
    older = series(engine, condition=virus, age_group="65 and older", source_id=dataset_id)
    assert [r["value"] for r in older] == [38.0]
    female = series(engine, condition=virus, sex="female", source_id=dataset_id)
    assert [r["value"] for r in female] == [17.0]
