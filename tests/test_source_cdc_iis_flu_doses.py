"""cdc_iis_flu_doses (registry flu vaccine doses, data.cdc.gov ivdz-qhnr) through the real catalog, on the
made-up records of its transform fixture."""

from __future__ import annotations

import copy
from pathlib import Path

from tests.fixture_lake_helpers import built, fixture_records, passing, series, suggested

DS = "cdc_iis_flu_doses"


def test_a_question_about_registry_doses_finds_this_source() -> None:
    row = suggested("flu vaccine doses recorded in immunization registries", DS)
    assert row is not None and row["can_answer"] != "no", row


def test_the_share_is_the_published_fraction_at_may(tmp_path: Path) -> None:
    engine = passing(tmp_path, DS)
    rows = series(
        engine,
        condition="Influenza vaccine doses",
        locations=["Michigan"],
        age_group="65+ years",
        source_id=DS,
    )
    assert [r["value"] for r in rows] == [0.62, 0.65]


def test_a_value_above_one_is_reported_as_a_change_of_scale(tmp_path: Path) -> None:
    records = copy.deepcopy(fixture_records(DS))
    records[0]["estimate"] = "62.0"
    _engine, manifest = built(tmp_path, DS, records)
    assert manifest.quality is not None
    got = {str(r["test"]): str(r["status"]) for r in manifest.quality["results"]}
    assert got["share_between_0_and_1"] == "warn"
