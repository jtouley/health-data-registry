"""cdc_hiv_diagnoses_characteristics and cdc_hiv_prevalence_characteristics (NHSS data release, Tables 1a and 12a,
www.cdc.gov) through the real catalog: CDC's own rows by sex and by age group, five years for a trend, the Total read
as the United States and never added from its groups.

Synthetic records only (hard rule 5): the values below are made up; the field names and labels are the publisher's.
"""

from __future__ import annotations

from collections.abc import Iterable
from pathlib import Path
from typing import Any

import pytest

from health_data_registry.query import Engine
from health_data_registry.registry import Registry, load_registry
from health_data_registry.store import build_snapshot, write_ndjson
from health_data_registry.tools import get_series, query_sql
from tests import conftest as snapshot_fetch
from tests.source_cdc_atlasplus_hiv_historic_helpers import DS as ATLAS_HIV

ROOT = Path(__file__).resolve().parents[1]
DX, PV = "cdc_hiv_diagnoses_characteristics", "cdc_hiv_prevalence_characteristics"
URL = "https://www.cdc.gov/hiv-data/media/files/2026/04/hiv_surveillance_data_release_tables_2024.xlsx"
YEARS = ["2020 (COVID-19 pandemic)a", "2021", "2022", "2023", "2024"]
THIN = " "


def _row(
    row: int, label: str, group: str, sub: str | None, counts: list[int], rates: list[str]
) -> dict[str, Any]:
    rec: dict[str, Any] = {"characteristic": label}
    for y, n, r in zip(YEARS, counts, rates, strict=True):
        rec[f"{y} | No."], rec[f"{y} | Rateb"] = str(n), r
    return {**rec, "sheet_row": str(row), "characteristic_group": group, "transmission_group": sub,
            "area": "United States", "document_url": URL, "document_sha256": "0" * 64,
            "document_retrieved_at": "2026-12-12T00:00:00+00:00"}  # fmt: skip


def _records(total: str, male: str, age: str, tg: str, female: str) -> list[dict[str, Any]]:
    return [
        _row(5, male, "Sex", None, [100, 120, 130, 140, 150], ["10", "12", "13", "14", "15"]),
        _row(6, female, "Sex", None, [20, 25, 30, 35, 40], ["2", "2.5", "3", "3.5", "4"]),
        _row(8, f"<{THIN}13", age, None, [1, 2, 1, 2, 1], ["0.1", "0.1", "0.1", "0.1", "0.1"]),
        _row(20, "65–69", age, None, [9, 10, 11, 12, 13], ["1", "1.1", "1.2", "1.3", "1.4"]),
        _row(
            24,
            "Black/African American",
            "Race/ethnicityc",
            None,
            [50, 60, 70, 80, 90],
            ["30", "33", "34", "35", "35"],
        ),
        _row(
            27,
            "Hispanic/Latino",
            "Race/ethnicityc",
            None,
            [30, 35, 40, 45, 50],
            ["13", "16", "18", "19", "19"],
        ),
        _row(34, "     Injection drug usef", "Transmission categoryd", tg, [5, 6, 7, 8, 9], ["—"] * 5),
        _row(
            39,
            "     Subtotal",
            "Transmission categoryd",
            tg,
            [100, 120, 130, 140, 150],
            ["11", "13", "14", "15", "16"],
        ),
        _row(
            45,
            "     Subtotal",
            "Transmission categoryd",
            tg.replace("Male (", "Female ("),
            [20] * 5,
            ["2"] * 5,
        ),
        _row(
            49,
            "     Subtotal",
            "Transmission categoryd",
            tg.replace("Male (≥", "Child (<"),
            [1] * 5,
            ["0.1"] * 5,
        ),
        _row(
            51,
            "Northeast",
            "Region of residencej",
            None,
            [120, 145, 160, 175, 190],
            ["6", "7", "8", "9", "10"],
        ),
        _row(55, total, "Region of residencej", None, [120, 145, 160, 175, 190], ["6", "7", "8", "9", "10"]),
    ]


TABLES = {
    DX: _records("Total", "Male ", "Age at diagnosis (yr)", f"Male (≥{THIN}13 yrs at diagnosis)", "Female "),
    PV: _records(
        "Totalk", "Male", "Age at end of year", f"     Male (≥{THIN}13 yrs at end of year)", "Female"
    ),
}


@pytest.fixture
def hiv_characteristics_engine(tmp_path: Path) -> tuple[Registry, Engine]:
    reg = load_registry(ROOT)
    lake = tmp_path / "hiv-characteristics-lake"
    lake.mkdir()
    for ds, recs in TABLES.items():
        path = tmp_path / f"{ds}.ndjson"
        write_ndjson(path, recs)
        build_snapshot(lake, reg.get(ds), [snapshot_fetch.raw_fetch(URL, recs)], [path])
    return reg, Engine(registry=reg, lake=lake)


def _rows(out: Any, ds: str) -> list[dict[str, Any]]:
    assert isinstance(out, dict) and "rows" in out, out
    return [
        r for r in (dict(zip(out["columns"], x, strict=True)) for x in out["rows"]) if r["source_id"] == ds
    ]


def _as_published_values(rows: Iterable[dict[str, Any]]) -> set[Any]:
    return {r["value"] for r in rows if r.get("observation_type") == "as_published"}


def _series(reg: Registry, eng: Engine, condition: str, **kw: Any) -> list[tuple[Any, Any]]:
    ds = kw.pop("ds", DX)
    out = get_series(reg, eng, condition=condition, locations=["United States"], fmt="json", **kw)
    return [(r["year"], r["value"]) for r in _rows(out, ds)]


def test_a_plain_hiv_question_reads_cdcs_total_for_five_years(
    hiv_characteristics_engine: tuple[Registry, Engine],
) -> None:
    reg, eng = hiv_characteristics_engine
    assert _series(reg, eng, "HIV", measure="cases") == [
        (2020, 120),
        (2021, 145),
        (2022, 160),
        (2023, 175),
        (2024, 190),
    ]
    assert _series(reg, eng, "HIV", measure="rate")[-1] == (2024, 10.0)  # CDC's own rate, as published


def test_a_question_about_women_reads_cdcs_female_row(
    hiv_characteristics_engine: tuple[Registry, Engine],
) -> None:
    reg, eng = hiv_characteristics_engine
    assert _series(reg, eng, "HIV", measure="cases", sex="women") == [
        (2020, 20), (2021, 25), (2022, 30), (2023, 35), (2024, 40)
    ]  # fmt: skip
    assert _series(reg, eng, "HIV", measure="cases", sex="men")[-1] == (2024, 150)  # 'Male ' as CDC prints it


def test_an_age_group_question_reads_cdcs_own_age_row(
    hiv_characteristics_engine: tuple[Registry, Engine],
) -> None:
    reg, eng = hiv_characteristics_engine
    assert _series(reg, eng, "HIV", measure="cases", age_group="65–69")[-1] == (2024, 13)
    assert _series(reg, eng, "HIV", measure="cases", age_group="under 13")[-1] == (2024, 1)  # CDC's '< 13'


def test_prevalence_answers_only_a_prevalence_question_and_has_the_same_breakdowns(
    hiv_characteristics_engine: tuple[Registry, Engine],
) -> None:
    reg, eng = hiv_characteristics_engine
    plain = get_series(reg, eng, condition="HIV", locations=["United States"], measure="cases", fmt="json")
    assert _rows(plain, PV) == []  # a plain HIV question never reads prevalence as diagnoses
    assert _series(reg, eng, "HIV prevalence", measure="cases", ds=PV)[-1] == (2024, 190)  # CDC's 'Totalk'
    assert _series(reg, eng, "HIV prevalence", measure="cases", sex="female", ds=PV)[-1] == (2024, 40)


def test_every_row_is_kept_and_a_transmission_rate_is_empty_never_zero(
    hiv_characteristics_engine: tuple[Registry, Engine],
) -> None:
    _reg, eng = hiv_characteristics_engine
    sql = (
        "SELECT sheet_row, year_label, year, characteristic, diagnoses, diagnosis_rate "
        "FROM cdc_hiv_diagnoses_characteristics ORDER BY sheet_row, year"
    )
    out = query_sql(eng, sql, fmt="json")
    rows = [dict(zip(out["columns"], r, strict=True)) for r in out["rows"]]
    assert len(rows) == 12 * 5  # every printed row, once per year
    first = rows[0]
    assert (
        first["year_label"] == "2020 (COVID-19 pandemic)a" and first["year"] == 2020
    )  # as printed, beside its year
    idu = [r for r in rows if r["sheet_row"] == 34]
    assert {r["diagnosis_rate"] for r in idu} == {None} and idu[0]["diagnoses"] == 5


def test_breakdowns_read_only_cdcs_sex_and_age_sections() -> None:
    for ds, age in ((DX, "Age at diagnosis (yr)"), (PV, "Age at end of year")):
        sem = load_registry(ROOT).get(ds).semantic
        by = {b.by: b for b in sem.breakdowns}
        assert by["sex"].filters == {"characteristic_group": "Sex"}
        assert by["age_group"].filters == {"characteristic_group": age}
        assert by["race_ethnicity"].filters == {"characteristic_group": "Race/ethnicityc"}
        assert all(m.endswith("_by_group") for b in by.values() for m in b.metrics.values())
        grouped = {m.name: m for m in sem.metrics}
        assert all(grouped[m].exclude_total_rows for b in by.values() for m in b.metrics.values())


def test_the_fetch_is_https_to_the_catalogued_cdc_host() -> None:
    for ds in (DX, PV):
        entry = load_registry(ROOT).get(ds).entry
        assert entry.source.host == "www.cdc.gov"
        assert entry.source.api_url.startswith("https://www.cdc.gov/")


def test_a_race_and_ethnicity_question_reads_cdcs_own_group_rows(
    hiv_characteristics_engine: tuple[Registry, Engine],
) -> None:
    """CDC's footnote c: persons who did not report Hispanic or Latino ethnicity were categorized by race, so each
    race group is non-Hispanic (label_groups); Hispanic/Latino persons can be of any race."""
    reg, eng = hiv_characteristics_engine
    assert _series(reg, eng, "HIV", measure="cases", race_ethnicity="Hispanic")[-1] == (
        2024,
        50,
    )  # Hispanic/Latino
    assert _series(reg, eng, "HIV", measure="rate", race_ethnicity="non-Hispanic Black")[-1] == (2024, 35.0)
    assert _series(reg, eng, "HIV", measure="rate", race_ethnicity="Black/African American")[-1] == (
        2024,
        35.0,
    )
    assert _series(reg, eng, "HIV prevalence", measure="cases", race_ethnicity="hispanic", ds=PV)[-1] == (
        2024,
        50,
    )
    any_origin = get_series(
        reg, eng, condition="HIV", locations=["United States"], race_ethnicity="Black", fmt="json"
    )
    # Black people of any origin are not CDC's group. Main now answers with everyone's figures and says so first.
    nearest = _rows(any_origin, DX)
    assert nearest and _as_published_values(nearest) >= {120, 190}
    assert 90 not in {r["value"] for r in nearest}  # not the Black/African American count
    assert any_origin["notes"][0].startswith("NOT EXACTLY WHAT WAS ASKED.")
    assert "for everyone, not for the group asked" in any_origin["notes"][0]


def test_beside_atlasplus_both_national_series_answer_each_named_for_what_it_counts(tmp_path: Path) -> None:
    """Two national HIV series now answer 'HIV in the United States': AtlasPlus (ages 13 and older, 2014-2024) and
    Table 1a (all ages, 2020-2024). Neither hides the other or refuses as ambiguous: a trend shows both, each labelled
    with the people it counts, and a comparison answers unpinned and pinned to either source."""
    from health_data_registry import analysis
    from tests.source_cdc_atlasplus_hiv_historic_helpers import RECORDS as ATLAS_RECORDS
    from tests.source_cdc_atlasplus_hiv_historic_helpers import URL as ATLAS_URL

    ATLAS = ATLAS_HIV

    reg = load_registry(ROOT)
    lake = tmp_path / "lake"
    lake.mkdir()
    for ds, url, recs in ((DX, URL, TABLES[DX]), (ATLAS, ATLAS_URL, ATLAS_RECORDS)):
        f = tmp_path / f"{ds}.ndjson"
        write_ndjson(f, recs)
        build_snapshot(lake, reg.get(ds), [snapshot_fetch.raw_fetch(url, recs)], [f])
    eng = Engine(registry=reg, lake=lake)
    trend = analysis.get_trend(reg, eng, condition="HIV", location="United States", fmt="json")
    rows = [dict(zip(trend["columns"], r, strict=True)) for r in trend["rows"]]
    by_source = {r["source_id"]: r["condition"] for r in rows}
    assert "ages 13 and older" in by_source[ATLAS] and "all ages" in by_source[DX]
    ask = {"condition": "HIV", "location": "United States", "year": 2022, "other_year": 2024, "fmt": "json"}
    for pin in ({}, {"source_id": DX}, {"source_id": ATLAS}):
        out = analysis.compare_rates(reg, eng, **ask, **pin)
        assert "refused" not in out and out["rows"], (pin, out)
