"""Group B streptococcal infant onset rates: CDC's table labels them per 100,000 population, its reports per 1,000 live
births. Made-up rows."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from pytest import mark

from health_data_registry import analysis, tools
from health_data_registry.query import Engine
from health_data_registry.registry import Registry, load_registry
from health_data_registry.store import build_snapshot, write_ndjson
from tests.abcs import ROOT
from tests.conftest import raw_fetch

DS, LABEL = "cdc_abcs_group_b_strep", "group B Streptococcus"
RATE, NEW = "Per 100,000 population", "Group B Streptococcus"


def _engine(tmp_path: Path, records: list[dict[str, str]]) -> tuple[Registry, Engine]:
    reg = load_registry(ROOT)
    lake = tmp_path / "lake"
    lake.mkdir()
    f = tmp_path / "r.ndjson"
    write_ndjson(f, records)
    build_snapshot(
        lake, reg.get(DS), [raw_fetch("https://data.cdc.gov/resource/95m5-agj4.json", records)], [f]
    )
    return reg, Engine(registry=reg, lake=lake)


def _onset_engine(tmp_path: Path) -> tuple[Registry, Engine]:
    onset = {"units": RATE, "bacteria": NEW, "topic": "Case rates", "viewby": "Infants, early and late-onset"}
    records = [{"year": y, "value": v, "viewby2": "Early-onset", **onset} for y, v in
               (("1997", "0.7"), ("1998", "0.6"), ("1999", "0.4"), ("2023", "0.18"), ("2024", "0.15"))]  # fmt: skip
    records.append({"year": "2024", "value": "8.3", "units": RATE, "bacteria": NEW, "topic": "Case rates",
                    "viewby": "Overall"})  # fmt: skip
    return _engine(tmp_path, records)


def test_an_early_onset_rate_is_per_1000_live_births_in_every_analysis(tmp_path: Path) -> None:
    """CDC's table labels it per 100,000 population; its reports give per 1,000 live births. No Census is used."""
    reg, eng = _onset_engine(tmp_path)
    asked = f"{LABEL} early-onset"
    where: dict[str, Any] = {"condition": asked, "source_id": DS, "fmt": "json"}
    for out in (
        analysis.get_rate(reg, eng, year=2024, **where),
        analysis.compare_rates(
            reg, eng, location="ABCs surveillance areas", year=2024, other_year=2023, **where
        ),
        analysis.get_trend(reg, eng, location="ABCs surveillance areas", **where),
    ):
        assert isinstance(out, dict)
        at = out["columns"].index("unit")
        units = {r[at] for r in out["rows"]}
        assert "per 1,000 live births in 2020 to 2024 (CDC doesn't say the unit of 1997 to 2019)" in units, (
            out["rows"]
        )
        assert "population" not in out["columns"]
        assert "per 100,000 population" not in {r[at] for r in out["rows"]}


def test_every_year_is_one_series_per_1000_live_births(tmp_path: Path) -> None:
    reg, eng = _onset_engine(tmp_path)
    asked: dict[str, Any] = {"condition": f"{LABEL} early-onset", "source_id": DS, "fmt": "json"}
    out = tools.get_series(reg, eng, year_start=1997, year_end=2024, **asked)
    assert isinstance(out, dict)
    at = {c: i for i, c in enumerate(out["columns"])}
    assert sorted(r[at["year"]] for r in out["rows"]) == [1997, 1998, 1999, 2023, 2024]
    (label,) = {r[at["condition"]] for r in out["rows"]}
    assert "per 1,000 live births" in label
    rate = analysis.get_rate(reg, eng, year=2024, **asked)
    assert isinstance(rate, dict)
    assert not any("1998" in n for n in rate["notes"]), rate["notes"]


def _rows(out: Any) -> list[dict[str, Any]]:
    assert isinstance(out, dict) and out.get("rows"), out
    return [dict(zip(out["columns"], r, strict=True)) for r in out["rows"]]


def test_a_pinned_plain_question_gets_the_all_ages_rate_alone(tmp_path: Path) -> None:
    """The onset rates are on another scale, so naming the source must not add them to a plain question."""
    reg, eng = _onset_engine(tmp_path)
    ask: dict[str, Any] = {"condition": LABEL, "source_id": DS, "fmt": "json"}
    where = {"location": "ABCs surveillance areas", **ask}
    for out in (
        tools.get_series(reg, eng, **ask),
        analysis.get_rate(reg, eng, year=2024, **ask),
        analysis.get_trend(reg, eng, **where),
        analysis.compare_rates(reg, eng, year=2024, other_year=2023, **where),
    ):
        assert not any("onset" in str(r["condition"]) for r in _rows(out)), out


@mark.parametrize("asked", [{"age_group": "<1"}, {"age_group": "65+"}], ids=["infants", "an older age"])
def test_an_onset_rate_is_never_called_a_figure_for_everyone(tmp_path: Path, asked: dict[str, str]) -> None:
    reg, eng = _onset_engine(tmp_path)
    out = tools.get_series(reg, eng, condition=f"{LABEL} early-onset", source_id=DS, fmt="json", **asked)
    assert isinstance(out, dict)
    assert not any("for everyone" in n for n in out["notes"]), out["notes"]


def test_an_onset_series_declares_the_newborn_ages_it_covers() -> None:
    reg = load_registry(ROOT)
    said = {
        s.condition.rsplit(" ", 1)[1]: s.covers_ages.said
        for s in reg.get(DS).semantic.series
        if s.asked_with and s.covers_ages
    }
    assert "under 7 days" in said["early-onset"] and "7 to 89 days" in said["late-onset"], said


@mark.parametrize("onset", ["early", "late"])
def test_an_onset_rate_by_race_is_read_from_its_own_view(tmp_path: Path, onset: str) -> None:
    by_race = {
        "units": RATE,
        "bacteria": NEW,
        "topic": "Case rates",
        "viewby": f"{onset.title()}-onset, by race",
    }
    records = [{"year": "2024", "value": v, "viewby2": race, **by_race}
               for race, v in (("Black", "0.34"), ("Overall", "0.15"))]  # fmt: skip
    reg, eng = _engine(tmp_path, records)
    out = tools.get_series(
        reg, eng, condition=f"{LABEL} {onset}-onset", race_ethnicity="Black", source_id=DS, fmt="json"
    )
    assert isinstance(out, dict)
    (row,) = _rows(out)
    assert row["value"] == 0.34, out
    assert (
        "per 1,000 live births for the years CDC's reports print" in row["condition"]
        and "Black" in row["condition"]
    ), row
    # The years themselves are in the notes, not in the label, which search_datasets ranks on.
    assert any("per 1,000 live births in CDC's 2020 to 2024 reports" in n for n in out["notes"]), out["notes"]
    assert not any("publishes it for" in n for n in out["notes"]), out["notes"]
