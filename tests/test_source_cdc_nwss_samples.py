"""CDC NWSS wastewater sample tables for measles, influenza A(H5) and mpox (data.cdc.gov akvg-8vrb, mtpu-urpp,
xpxn-rzgz) through the real catalog, on the made-up records of their transform fixtures.

The tables hold some rows under non-commercial terms, so each source is read live and never stored.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.fixture_lake_helpers import fixture_records, live_engine, registry, series, suggested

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


def test_a_sample_with_nothing_detected_stays_zero_and_sites_are_never_added(tmp_path: Path) -> None:
    engine = live_engine(tmp_path, "cdc_nwss_measles")
    rows = series(engine, condition="measles wastewater", source_id="cdc_nwss_measles")
    assert sorted(r["value"] for r in rows) == [0.0, 1500.5]
