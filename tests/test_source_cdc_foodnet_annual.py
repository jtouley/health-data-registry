"""cdc_foodnet_annual (FoodNet Fast annual summaries, wwwn.cdc.gov) through the real catalog.

Synthetic records only (hard rule 5): the values below are made up; the field names, table names and labels are
the publisher's.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from health_data_registry import analysis, tools
from health_data_registry.query import Engine
from health_data_registry.registry import Registry, load_registry
from health_data_registry.store import build_snapshot, write_ndjson
from tests.conftest import raw_fetch

ROOT = Path(__file__).resolve().parents[1]
DS = "cdc_foodnet_annual"
API = "https://wwwn.cdc.gov/FoodNetFast/api/annualsummary/Results"


def _doc(year: int) -> dict[str, str]:
    return {"Year": str(year), "document_url": f"{API}?year={year}", "document_sha256": "ab" * 32,
            "document_retrieved_at": "2026-12-11T00:00:00+00:00"}  # fmt: skip


def _total(pathogen: str, year: int, cases: int, rate: str) -> dict[str, str]:
    return {"summary_table": "PathogenCaseCounts", "Pathogen": pathogen, "NumberOfCases": str(cases),
            "Population": "1000000", "Incidence": rate, "NumberHospitalized": "1", "NumberDeaths": "2",
            "NumberOutbreak": "0", "NumberTravel": "0", **_doc(year)}  # fmt: skip


def _age(pathogen: str, year: int, age: str, rate: str) -> dict[str, str]:
    return {"summary_table": "PathogenByAge", "Pathogen": pathogen, "DemographicId": "14", "Demographic": age,
            "NumberOfCases": "5", "Population": "100000", "Incidence": rate, **_doc(year)}  # fmt: skip


def _site(pathogen: str, year: int, site: str, rate: str) -> dict[str, str]:
    return {"summary_table": "PathogenBySite", "Pathogen": pathogen, "StateFipsCode": "6", "StateName": site,
            "NumberOfCases": "3", "Population": "100000", "Incidence": rate, **_doc(year)}  # fmt: skip


CAMPY = "<i>Campylobacter</i>"
RECORDS = [
    *(_total(CAMPY, y, 200 + y - 2019, f"{20 + y - 2019}.00") for y in range(2019, 2024)),
    _total(CAMPY, 2024, 90, "9.00"),
    _total("STEC", 2023, 50, "5.00"),
    _age("Campylobacter", 2023, "65+ years", "30.00"),
    _age("Campylobacter", 2023, "<5 years", "25.00"),
    _site(CAMPY, 2023, "CA", "40.00"),
]


@pytest.fixture
def real(tmp_path: Path) -> tuple[Registry, Engine]:
    reg = load_registry(ROOT)
    lake = tmp_path / "lake"
    lake.mkdir()
    f = tmp_path / "f.ndjson"
    write_ndjson(f, RECORDS)
    build_snapshot(lake, reg.get(DS), [raw_fetch(API, RECORDS)], [f])
    return reg, Engine(registry=reg, lake=lake, hub=None, fetch_at_run_time=False)


def _table(out: Any) -> list[dict[str, Any]]:
    assert isinstance(out, dict) and "rows" in out, out
    return [dict(zip(out["columns"], r, strict=True)) for r in out["rows"]]


def test_a_plain_pathogen_question_is_left_to_the_sources_that_report_by_place() -> None:
    """Every FoodNet series is gated: a bare 'Campylobacter' or 'salmonellosis' never gets the FoodNet sites."""
    reg = load_registry(ROOT)
    for q in ("Campylobacter", "Salmonella", "salmonellosis", "STEC", "Campylobacter outbreaks"):
        assert all(ds.id != DS for ds, _ in tools.series_for(reg, q)), q
    for q in ("Campylobacter incidence", "Campylobacter rate", "FoodNet Campylobacter"):
        found = {(ds.id, s.metric) for ds, s in tools.series_for(reg, q, "rate")}
        assert found == {(DS, "incidence_all_sites")}, q


def test_incidence_is_read_as_published_for_the_sites_only(real: tuple[Registry, Engine]) -> None:
    reg, eng = real
    out = tools.get_series(reg, eng, condition="Campylobacter incidence", measure="rate", fmt="json")
    rows = _table(out)
    assert {(r["year"], r["value"]) for r in rows} == {(y, 20.0 + y - 2019) for y in range(2019, 2024)} | {
        (2024, 9.0)
    }
    assert all("FoodNet surveillance sites" in r["location"] and "not a state" in r["location"] for r in rows)
    notes = " ".join(out.get("notes", []))
    assert "what it is not" in notes and "not comparable" in notes


def test_age_groups_are_cdcs_own_rows(real: tuple[Registry, Engine]) -> None:
    reg, eng = real
    rows = _table(
        tools.get_series(
            reg, eng, condition="Campylobacter incidence", measure="rate", age_group="65+", fmt="json"
        )
    )
    assert [(r["year"], r["value"]) for r in rows] == [(2023, 30.0)]


def test_a_site_never_answers_for_its_state(real: tuple[Registry, Engine]) -> None:
    reg, eng = real
    out = tools.get_series(
        reg, eng, condition="Campylobacter incidence", locations=["California"], measure="rate", fmt="json"
    )
    rows = _table(out) if isinstance(out, dict) and "rows" in out else []
    assert all(r["value"] != 40.0 for r in rows)


def test_the_trend_is_split_at_cdcs_2024_campylobacter_change(real: tuple[Registry, Engine]) -> None:
    reg, eng = real
    out = analysis.get_trend(
        reg, eng, condition="Campylobacter incidence", location="FoodNet surveillance sites", source_id=DS,
        fmt="json",
    )  # fmt: skip
    assert isinstance(out, dict), out
    text = " ".join(str(x) for x in out.get("notes", []))
    assert "case definition changed in 2024" in text
    periods = {str(r[out["columns"].index("period")]) for r in out["rows"]}
    assert any(p.startswith("2019") and p.endswith("2023") for p in periods), periods
    assert not any(p.endswith("2024") and p.startswith("2019") for p in periods), periods


def test_gbd_keys_only_where_gbd_models_the_pathogen() -> None:
    entry = load_registry(ROOT).get(DS).entry
    assert entry.gbd.location_column is None
    assert {c.condition: c.pathogen for c in entry.gbd.causes} == {
        "Campylobacter (FoodNet)": "Campylobacter",
        "Salmonella (FoodNet)": "Non-typhoidal Salmonella",
        "Shigella (FoodNet)": "Shigella",
        "Cryptosporidium (FoodNet)": "Cryptosporidium",
    }
