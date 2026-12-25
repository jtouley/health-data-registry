"""Group B streptococcal infant onset rates: CDC's table labels them per 100,000 population, its reports per 1,000 live
births. Made-up rows."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from health_data_registry import analysis, tools
from health_data_registry.query import Engine
from health_data_registry.registry import Registry, load_registry
from health_data_registry.store import build_snapshot, write_ndjson
from tests.abcs import ROOT
from tests.conftest import raw_fetch

DS, LABEL = "cdc_abcs_group_b_strep", "group B Streptococcus"
RATE, NEW = "Per 100,000 population", "Group B Streptococcus"


def _onset_engine(tmp_path: Path) -> tuple[Registry, Engine]:
    reg = load_registry(ROOT)
    lake = tmp_path / "lake"
    lake.mkdir()
    onset = {"units": RATE, "bacteria": NEW, "topic": "Case rates", "viewby": "Infants, early and late-onset"}
    records = [{"year": y, "value": v, "viewby2": "Early-onset", **onset} for y, v in
               (("1997", "0.7"), ("1998", "0.6"), ("1999", "0.4"), ("2023", "0.18"), ("2024", "0.15"))]  # fmt: skip
    records.append({"year": "2024", "value": "8.3", "units": RATE, "bacteria": NEW, "topic": "Case rates",
                    "viewby": "Overall"})  # fmt: skip
    f = tmp_path / "r.ndjson"
    write_ndjson(f, records)
    build_snapshot(
        lake, reg.get(DS), [raw_fetch("https://data.cdc.gov/resource/95m5-agj4.json", records)], [f]
    )
    return reg, Engine(registry=reg, lake=lake)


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
        assert "per 1,000 live births" in {r[at] for r in out["rows"]}, out["rows"]
        assert "population" not in out["columns"]
        assert "per 100,000 population" not in {r[at] for r in out["rows"]}


def test_every_rate_beside_an_onset_rate_says_its_own_base(tmp_path: Path) -> None:
    reg, eng = _onset_engine(tmp_path)
    out = tools.get_series(
        reg, eng, condition=LABEL, year_start=2024, year_end=2024, source_id=DS, fmt="json"
    )
    assert isinstance(out, dict)
    at = {c: i for i, c in enumerate(out["columns"])}
    bases = {r[at["value"]]: r[at["condition"]] for r in out["rows"]}
    assert "per 100,000" in bases[8.3] and "per 1,000 live births" in bases[0.15], bases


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
