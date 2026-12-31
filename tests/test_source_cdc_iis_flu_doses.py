"""cdc_iis_flu_doses (registry flu vaccine doses, data.cdc.gov ivdz-qhnr) through the real catalog, on the
made-up records of its transform fixture."""

from __future__ import annotations

import copy
from pathlib import Path

import pytest

from health_data_registry import tools
from health_data_registry.registry import load_registry
from tests.fixture_lake_helpers import built, fixture_records, passing, series, suggested

DS = "cdc_iis_flu_doses"
ROOT = Path(__file__).resolve().parents[1]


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


def test_a_new_york_answer_says_the_city_is_left_out(tmp_path: Path) -> None:
    records = copy.deepcopy(fixture_records(DS))
    records += [{**r, "jurisdiction": "New York State"} for r in records if r["jurisdiction"] == "Michigan"]
    engine = built(tmp_path, DS, records)[0]
    out = tools.get_series(
        load_registry(ROOT), engine, condition="Influenza vaccine doses", locations=["New York"],
        age_group="65+ years", source_id=DS, fmt="json",
    )  # fmt: skip
    assert "without New York City" in str(out), out


@pytest.mark.parametrize(
    ("asked", "label"),
    [("Palau", "Republic of Palau"), ("Northern Mariana Islands", "N. Mariana Islands")],
)
def test_a_pacific_jurisdiction_is_found_by_its_usual_name(tmp_path: Path, asked: str, label: str) -> None:
    records = copy.deepcopy(fixture_records(DS))
    records += [{**r, "jurisdiction": label} for r in records if r["jurisdiction"] == "Michigan"]
    engine = built(tmp_path, DS, records)[0]
    rows = series(
        engine, condition="Influenza vaccine doses", locations=[asked], age_group="65+ years", source_id=DS
    )
    assert [r["value"] for r in rows] == [0.62, 0.65]
