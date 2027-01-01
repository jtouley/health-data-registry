"""CDC NCHHSTP AtlasPlus STI data (cdc_atlasplus_sti): chlamydia, gonorrhea and syphilis by state, race/ethnicity,
sex and age group, through the real catalog, decoded by the codebook records of the same load (ADR 0023 section 5).

Synthetic records only (hard rule 5): the counts and rates below are made up; the ids and labels are AtlasPlus's.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import duckdb
import pytest

from health_data_registry import quality, tools
from health_data_registry.query import Engine
from health_data_registry.registry import Registry, RegistryError, _check_row_flag, load_registry
from health_data_registry.staging import ContractLayoutRefused
from health_data_registry.store import build_snapshot, write_ndjson
from tests.conftest import raw_fetch

ROOT = Path(__file__).resolve().parents[1]
DS = "cdc_atlasplus_sti"
DATA = "https://gis.cdc.gov/api/AtlasPlus/qtOutputData"
BOOK = "https://gis.cdc.gov/api/AtlasPlus/getInitData/0"
WHEN = "2026-12-12T00:00:00+00:00"

# id, label, variable type: AtlasPlus's own codebook entries for the ids the rows below use.
CODEBOOK = [
    (206, "Chlamydia", 1), (208, "Primary and Secondary Syphilis", 1), (214, "Congenital Syphilis", 1),
    (544, "2022", 2), (545, "2023", 2), (5000, "United States", 3), (5023, "Michigan", 3), (5036, "Ohio", 3),
    (400, "Not Suppressed", 4), (401, "Data suppressed", 4), (402, "Data not available", 4),
    (551, "All races/ethnicities", 5), (554, "Black/African American", 5), (555, "Hispanic/Latino", 5),
    (557, "White", 5), (559, "Unknown", 5), (601, "Both sexes", 6), (602, "Male", 6), (603, "Female", 6),
    (651, "All age groups", 7), (660, "20-24", 7), (801, "All transmission categories", 8),
]  # fmt: skip
ALL = (551, 601, 651, 801)  # all races/ethnicities, both sexes, all age groups, all transmission categories


def _data(ind: int, year: int, geo: int, sup: int, race: int, sex: int, age: int, rate: str | None,
          cases: int | None, pop: int | None) -> dict[str, str | None]:  # fmt: skip
    values: list[Any] = [
        ind,
        year,
        geo,
        sup,
        race,
        sex,
        age,
        801,
        rate,
        cases,
        pop,
        None,
        None,
        None,
        None,
        None,
    ]
    rec: dict[str, str | None] = {"record_kind": "sourcedata"}
    rec.update({f"p{i:02d}": None if v is None else str(v) for i, v in enumerate(values)})
    return {**rec, "document_url": DATA, "document_sha256": "1" * 64, "document_retrieved_at": WHEN}


def _book() -> list[dict[str, str | None]]:
    return [
        {"record_kind": "codebook", "id": str(i), "name": n, "sortid": None, "vtid": str(t),
         "document_url": BOOK, "document_sha256": "2" * 64, "document_retrieved_at": WHEN}
        for i, n, t in CODEBOOK
    ]  # fmt: skip


MI, OH, US = 5023, 5036, 5000
ROWS = [
    _data(206, 544, MI, 400, *ALL[:3], "380.0", 38000, 10000000),
    _data(206, 545, MI, 400, *ALL[:3], "400.0", 40000, 10000000),
    _data(206, 545, OH, 400, *ALL[:3], "450.0", 52650, 11700000),
    _data(206, 545, MI, 400, 551, 603, 651, "600.0", 30000, 5000000),
    _data(206, 545, MI, 400, 551, 602, 651, "200.0", 10000, 5000000),
    _data(206, 545, MI, 400, 554, 601, 651, "1500.0", 21000, 1400000),
    _data(206, 545, MI, 400, 557, 601, 651, "150.0", 11000, 7300000),
    _data(206, 545, MI, 400, 555, 601, 651, "300.0", 1800, 600000),
    _data(206, 545, MI, 402, 559, 601, 651, None, 6000, None),
    _data(206, 545, MI, 400, 554, 603, 660, "5000.0", 900, 18000),
    _data(206, 545, MI, 400, 551, 601, 660, "2000.0", 14000, 700000),
    _data(208, 545, MI, 401, 555, 601, 651, None, None, 600000),
    _data(214, 545, US, 400, *ALL[:3], "100.0", 3600, 3600000),
    _data(214, 545, MI, 400, *ALL[:3], "50.0", 55, 110000),
]
RECORDS = [*_book(), *ROWS]


@pytest.fixture
def atlasplus_sti_engine(tmp_path: Path) -> tuple[Registry, Engine]:
    reg = load_registry(ROOT)
    lake = tmp_path / "lake"
    lake.mkdir()
    path = tmp_path / "atlasplus_sti.ndjson"
    write_ndjson(path, RECORDS)
    build_snapshot(lake, reg.get(DS), [raw_fetch(DATA, RECORDS)], [path])
    engine = Engine(registry=reg, lake=lake, hub=None, fetch_at_run_time=False)
    return reg, engine


def _table(out: Any) -> list[dict[str, Any]]:
    assert isinstance(out, dict) and "columns" in out and "rows" in out, out
    return [dict(zip(out["columns"], row, strict=True)) for row in out["rows"]]


def _series(
    reg: Registry, eng: Engine, condition: str, measure: str = "cases", **kw: Any
) -> list[dict[str, Any]]:
    return _table(tools.get_series(reg, eng, condition=condition, locations=["Michigan"], source_id=DS,
                                   measure=measure, fmt="json", **kw))  # fmt: skip


def test_the_load_keeps_every_data_row_decoded_and_leaves_the_codebook_out(
    atlasplus_sti_engine: tuple[Registry, Engine],
) -> None:
    reg, eng = atlasplus_sti_engine
    rows = _table(tools.query_sql(eng, sql=f"SELECT indicator, year, geography, suppression, race_ethnicity, "
                                  f"sex, age_group, cases FROM {DS} ORDER BY cases", fmt="json"))  # fmt: skip
    assert len(rows) == len(ROWS)  # every data row, none of the codebook's records
    assert {r["indicator"] for r in rows} == {
        "Chlamydia",
        "Primary and Secondary Syphilis",
        "Congenital Syphilis",
    }
    assert {r["suppression"] for r in rows} == {"Not Suppressed", "Data suppressed", "Data not available"}
    unknown = [r for r in rows if r["race_ethnicity"] == "Unknown"]
    assert unknown == [{"indicator": "Chlamydia", "year": 2023, "geography": "Michigan",
                        "suppression": "Data not available", "race_ethnicity": "Unknown", "sex": "Both sexes",
                        "age_group": "All age groups", "cases": 6000}]  # fmt: skip


def test_every_series_pins_every_group_to_cdcs_all_groups_category() -> None:
    for s in load_registry(ROOT).get(DS).semantic.series:
        assert s.filters == {"age": "All age groups", "race": "All races/ethnicities", "sex": "Both sexes",
                             "transmission": "All transmission categories"}, s.label  # fmt: skip


def test_a_plain_chlamydia_question_reads_cdcs_own_total_row(
    atlasplus_sti_engine: tuple[Registry, Engine],
) -> None:
    reg, eng = atlasplus_sti_engine
    rows = [r for r in _series(reg, eng, "Chlamydia") if r["source_id"] == DS]
    assert sorted((r["year"], r["value"]) for r in rows) == [(2022, 38000.0), (2023, 40000.0)]
    rates = {r["year"]: r["value"] for r in _series(reg, eng, "Chlamydia", "rate") if r["source_id"] == DS}
    assert rates == {2022: 380.0, 2023: 400.0}  # CDC's own rates, never recomputed


def test_women_read_cdcs_female_row(atlasplus_sti_engine: tuple[Registry, Engine]) -> None:
    reg, eng = atlasplus_sti_engine
    rows = [r for r in _series(reg, eng, "Chlamydia", sex="women") if r["source_id"] == DS]
    assert [(r["year"], r["value"]) for r in rows] == [(2023, 30000.0)]
    assert all("sex: Female" in r["condition"] for r in rows), rows


def test_a_race_group_reads_cdcs_non_hispanic_row_under_cdcs_label(
    atlasplus_sti_engine: tuple[Registry, Engine],
) -> None:
    """'non-Hispanic Black' reads CDC's 'Black/African American' row: AtlasPlus's notes say every race group but
    Hispanic/Latino is non-Hispanic."""
    reg, eng = atlasplus_sti_engine
    rows = [
        r for r in _series(reg, eng, "Chlamydia", race_ethnicity="non-Hispanic Black") if r["source_id"] == DS
    ]
    assert [(r["year"], r["value"]) for r in rows] == [(2023, 21000.0)]
    assert all("race/ethnicity: Black/African American" in r["condition"] for r in rows), rows
    hisp = [r for r in _series(reg, eng, "Chlamydia", race_ethnicity="Hispanic") if r["source_id"] == DS]
    assert [(r["year"], r["value"]) for r in hisp] == [(2023, 1800.0)]


def test_an_age_group_reads_cdcs_own_row_never_a_sum(atlasplus_sti_engine: tuple[Registry, Engine]) -> None:
    reg, eng = atlasplus_sti_engine
    rows = [r for r in _series(reg, eng, "Chlamydia", age_group="20-24") if r["source_id"] == DS]
    assert [(r["year"], r["value"]) for r in rows] == [(2023, 14000.0)]


def test_congenital_syphilis_rate_is_per_live_births() -> None:
    model = load_registry(ROOT).get(DS).semantic
    metric = next(m for m in model.metrics if m.name == "congenital_syphilis_rate")
    measure = next(m for m in model.measures if m.name == metric.measure)
    assert measure.unit == "per 100,000 live births"
    others = [m for m in model.metrics if m.name.endswith("_rate") and m.name != "congenital_syphilis_rate"]
    assert {next(x for x in model.measures if x.name == m.measure).unit for m in others} == {
        "per 100,000 population"
    }


def test_a_year_code_the_codebook_does_not_list_keeps_the_row_and_its_label(tmp_path: Path) -> None:
    """One unknown year code never holds back the load (ADR 0018): the row stays, year is empty, year_label keeps
    the text, and the warning rules year_decoded and every_code_in_the_codebook count it."""
    reg = load_registry(ROOT)
    recs = [*RECORDS, _data(206, 599, MI, 400, *ALL[:3], "1.0", 7, 700000)]
    f = tmp_path / "a.ndjson"
    write_ndjson(f, recs)
    lake = tmp_path / "lake"
    lake.mkdir()
    build_snapshot(lake, reg.get(DS), [raw_fetch(DATA, recs)], [f])
    eng = Engine(registry=reg, lake=lake, hub=None, fetch_at_run_time=False)
    rows = _table(
        tools.query_sql(eng, sql=f"SELECT year, year_label, cases FROM {DS} WHERE cases = 7", fmt="json")
    )
    assert rows == [{"year": None, "year_label": "not in CDC's codebook of 2026-12-12: code 599", "cases": 7}]


def test_a_codebook_that_lists_a_code_twice_stops_the_load(tmp_path: Path) -> None:
    """Two labels for one code and type would repeat rows: the load is refused rather than pick one."""
    reg = load_registry(ROOT)
    twice = [*RECORDS, {**_book()[0], "name": "Chlamydia (again)"}]
    f = tmp_path / "a.ndjson"
    write_ndjson(f, twice)
    lake = tmp_path / "lake"
    lake.mkdir()
    with pytest.raises(ContractLayoutRefused, match="rows from"):
        build_snapshot(lake, reg.get(DS), [raw_fetch(DATA, twice)], [f])


@pytest.mark.parametrize("kind", ["varvals", None])
def test_a_record_of_another_kind_stops_the_load(tmp_path: Path, kind: str | None) -> None:
    """A raw record that is neither a data row nor a codebook record would be left out of staging unseen: the load
    is refused instead (#1072 review)."""
    reg = load_registry(ROOT)
    other = [*RECORDS, {**ROWS[0], "record_kind": kind}]
    f = tmp_path / "a.ndjson"
    write_ndjson(f, other)
    lake = tmp_path / "lake"
    lake.mkdir()
    with pytest.raises(ContractLayoutRefused, match="neither a data row"):
        build_snapshot(lake, reg.get(DS), [raw_fetch(DATA, other)], [f])


def test_data_rows_without_a_codebook_stop_the_load(tmp_path: Path) -> None:
    """Data rows with the codebook's fields but no codebook record (a changed answer, or a wrong codebook_kind) would
    label every code unknown: the load is refused (#1072 review)."""
    reg = load_registry(ROOT)
    rows = [{**r, "id": None, "name": None, "sortid": None, "vtid": None} for r in ROWS]
    f = tmp_path / "a.ndjson"
    write_ndjson(f, rows)
    lake = tmp_path / "lake"
    lake.mkdir()
    with pytest.raises(ContractLayoutRefused, match="no CDC codebook records"):
        build_snapshot(lake, reg.get(DS), [raw_fetch(DATA, rows)], [f])


_COLS = {"indicator": "VARCHAR", "year": "BIGINT", "year_label": "VARCHAR", "geography": "VARCHAR", "suppression": "VARCHAR",
         "race_ethnicity": "VARCHAR", "sex": "VARCHAR", "age_group": "VARCHAR", "transmission_category": "VARCHAR",
         "cases": "BIGINT", "rate": "DOUBLE"}  # fmt: skip


def _status(rows: list[dict[str, Any]], rule_id: str) -> str:
    matched = [rule for rule in quality.rules_for(load_registry(ROOT).get(DS).contract) if rule.id == rule_id]
    assert len(matched) == 1, rule_id
    con = duckdb.connect()
    names = list(_COLS)
    con.execute("CREATE TABLE sti_rule (" + ", ".join(f"{name} {_COLS[name]}" for name in names) + ")")
    defaults = {
        "indicator": "Chlamydia",
        "year": 2023,
        "year_label": None,
        "geography": "Michigan",
        "suppression": "Not Suppressed",
        "race_ethnicity": "All races/ethnicities",
        "sex": "Both sexes",
        "age_group": "All age groups",
        "transmission_category": "All transmission categories",
        "cases": 1,
        "rate": 1.0,
    }
    for override in rows:
        rec = {**defaults, **override}
        con.execute(
            "INSERT INTO sti_rule VALUES (" + ", ".join("?" * len(names)) + ")",
            [rec[name] for name in names],
        )
    return str(quality.run_rules(con, "sti_rule", matched).results[0]["status"])


def test_each_rule_fires_on_the_case_it_names() -> None:
    unknown = "not in CDC's codebook of 2026-12-12: code 999"
    assert _status([{}], "every_code_in_the_codebook") == "pass"
    assert _status([{"race_ethnicity": unknown}], "every_code_in_the_codebook") == "warn"
    assert _status([{"geography": unknown}], "every_code_in_the_codebook") == "warn"
    assert _status([{"year": None, "year_label": unknown}], "every_code_in_the_codebook") == "warn"
    assert _status([{"year": None, "year_label": unknown}], "year_decoded") == "warn"
    assert _status([{"indicator": "Chlamydial infection"}], "indicator_is_an_sti_indicator") == "warn"
    assert _status([{"age_group": "All ages"}], "age_group_is_a_published_group") == "warn"
    assert _status([{"transmission_category": "All"}], "transmission_category_is_all") == "warn"
    assert (
        _status([{"race_ethnicity": "Asian/Pacific Islander"}], "race_ethnicity_is_a_published_group")
        == "warn"
    )
    assert _status([{"sex": "Woman"}], "sex_is_a_published_category") == "warn"
    assert _status([{}, {}], "one_row_per_cell") == "warn"
    assert (
        _status([{"cases": None, "suppression": "Data suppressed"}], "a_count_or_a_suppression_code")
        == "pass"
    )
    assert _status([{"cases": None}], "a_count_or_a_suppression_code") == "warn"


def test_congenital_syphilis_still_returns_its_cases_and_its_live_birth_rate(
    atlasplus_sti_engine: tuple[Registry, Engine],
) -> None:
    """The per-population rate template leaves the label out; its own series still serve it."""
    reg, eng = atlasplus_sti_engine
    rows = _table(tools.get_series(reg, eng, condition="Congenital Syphilis", locations=["United States"],
                                   source_id=DS, fmt="json"))  # fmt: skip
    assert {(r["measure"], r["value"]) for r in rows} == {("cases", 3600), ("rate", 100.0)}
    assert any("per 100,000 live births" in r["condition"] for r in rows)


@pytest.mark.parametrize("condition", ["congenital syphilis", "Syphilis, Congenital"])
@pytest.mark.parametrize(("place", "rate"), [("Michigan", 50.0), ("United States", 100.0)])
def test_either_name_of_congenital_syphilis_gets_cdcs_rate_per_live_births(
    atlasplus_sti_engine: tuple[Registry, Engine], condition: str, place: str, rate: float
) -> None:
    """#1288: the weekly tables' name ("Syphilis, Congenital") reaches CDC's own rate too."""
    reg, eng = atlasplus_sti_engine
    rows = _table(tools.get_rate(reg, eng, condition=condition, year=2023, locations=[place], fmt="json"))
    assert (rate, "per 100,000 live births") in {(r["value"], r["unit"]) for r in rows}


@pytest.mark.parametrize("measure", ["cases", "rate"])
def test_a_withheld_rate_gives_cdcs_reason_as_a_withheld_count_does(
    atlasplus_sti_engine: tuple[Registry, Engine], measure: str
) -> None:
    """CDC's suppression code is for the whole row (the contract's description), so the rate names it too."""
    reg, eng = atlasplus_sti_engine
    (r,) = _series(reg, eng, "Primary and Secondary Syphilis", measure, race_ethnicity="Hispanic")
    assert r["value"] is None and r["flag"] == "Data suppressed"
    assert 'the publisher marks it "Data suppressed"; meaning: CDC withheld the figures' in r["period_status"]
    assert "empty" not in r["period_status"]


@pytest.mark.parametrize(
    ("measure", "flag", "why"),
    [("rate", "geography", "with flagCodes"), ("cases", "suppression", "the flag")],
)
def test_a_row_flag_is_a_coded_column_for_a_measure_without_its_own(
    measure: str, flag: str, why: str
) -> None:
    ds = load_registry(ROOT).get(DS)
    m = ds.semantic.measure(measure).model_copy(update={"row_flag": flag})
    with pytest.raises(RegistryError, match=why):
        _check_row_flag(DS, ds.contract, m)
