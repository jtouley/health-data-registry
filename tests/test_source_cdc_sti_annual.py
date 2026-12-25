"""cdc_sti_annual (STI Surveillance, 2024 provisional data files, www.cdc.gov) through the real catalog.

Synthetic records only (hard rule 5): the values below are made up; the field names and labels are the publisher's.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import duckdb
import pytest

from health_data_registry import analysis, quality, tools
from health_data_registry.query import Engine
from health_data_registry.registry import Registry, load_registry
from health_data_registry.store import build_snapshot, write_ndjson
from tests.conftest import raw_fetch
from tests.smoke.fixtures import CENSUS, CENSUS_URL

ROOT = Path(__file__).resolve().parents[1]
DS = "cdc_sti_annual"
URL = "https://www.cdc.gov/sti-statistics/media/files/2025/09/STI-Surveillance-Report-2024-Provisional_data-files.zip"
PINNED = "b02c137cd63cd25a49a896a7cbf0fcf0ca614b58e4ec09b86969b3fc65f82439"  # the catalog's expected_sha256


DOC = {"document_url": URL, "document_sha256": PINNED, "document_retrieved_at": "2026-12-05T00:00:00+00:00"}
CASES_FILE = "Public Spreadsheets/STI - Cases by Year (US 2015-2024).xlsx"
CT_FILE = "Public Spreadsheets/CT - Rates by Sex (US 2015-2024).xlsx"
GC_FILE = "Public Spreadsheets/GC - Rates by Sex (US 2015-2024).xlsx"
PS_FILE = "Public Spreadsheets/PS Syphilis - Rates by Sex (US 2015-2024).xlsx"
WOMEN_FILE = "Public Spreadsheets/Syphilis - Cases Women by Stage and Year (US 2015-2024).xlsx"
MEN_FILE = "Public Spreadsheets/Syphilis - Cases Men by Stage and Year (US 2015-2024).xlsx"


def _row(sti: str, year: str, cases: str) -> dict[str, str]:
    return {"STI": sti, "Year": year, "Cases": cases, "STI (number format)": "General",
            "Year (number format)": "General", "Cases (number format)": "General", **DOC,
            "data_file": CASES_FILE}  # fmt: skip


def _rate(member: str, sti: str, year: str, sex: str, rate: str) -> dict[str, str]:
    return {"STI": sti, "Year": year, "Sex": sex, "Rate": rate, "STI (number format)": "General",
            "Year (number format)": "General", "Sex (number format)": "General",
            "Rate (number format)": "General", **DOC, "data_file": member}  # fmt: skip


def _stage(member: str, year: str, sex: str, stage: str, cases: str) -> dict[str, str]:
    return {"Year": year, "Sex": sex, "Syphilis Stage": stage, "Cases": cases, "Year (number format)": "General",
            "Sex (number format)": "General", "Syphilis Stage (number format)": "General",
            "Cases (number format)": "General", **DOC, "data_file": member}  # fmt: skip


RECORDS = [
    _row("Chlamydia", "2023", "1000"),
    _row("Chlamydia", "2024*", "900"),
    _row("Gonorrhea", "2023", "400"),
    _row("Total syphilis", "2023", "200"),
    *(_row("Gonorrhea", y, c) for y, c in (("2021", "300"), ("2022", "350"), ("2024*", "420"))),
    *(_rate(CT_FILE, "Chlamydia", y, sex, r) for y in ("2023", "2024*")
      for sex, r in (("Men", "300.5"), ("Women", "600.25"), ("Total", "450.0"))),
    *(_rate(GC_FILE, "Gonorrhea", "2023", sex, r) for sex, r in (("Men", "220.0"), ("Women", "130.0"), ("Total", "175.0"))),
    *(_rate(PS_FILE, "Primary and secondary syphilis", "2023", sex, r)
      for sex, r in (("Men", "23.5"), ("Women", "8.0"), ("Total", "15.5"))),
    _stage(WOMEN_FILE, "2023", "Female", "Primary and secondary", "130"),
    _stage(WOMEN_FILE, "2023", "Female", "Unknown duration or late", "370"),
    _stage(MEN_FILE, "2023", "Male", "Primary and secondary", "390"),
    _stage(MEN_FILE, "2023", "Male", "Unknown duration or late", "600"),
]  # fmt: skip
# A synthetic Census denominator: one state row, every year the same, so the nation's population is that row.
POP = [{"SUMLEV": "040", "REGION": "1", "DIVISION": "2", "STATE": "26", "COUNTY": "000", "STNAME": "Michigan",
        "CTYNAME": "Michigan"} | dict.fromkeys((f"POPESTIMATE{y}" for y in range(2020, 2026)), str(10**6))]  # fmt: skip


@pytest.fixture
def real(tmp_path: Path) -> tuple[Registry, Engine]:
    reg = load_registry(ROOT)
    lake = tmp_path / "lake"
    lake.mkdir()
    f = tmp_path / "p.ndjson"
    write_ndjson(f, RECORDS)
    build_snapshot(lake, reg.get(DS), [raw_fetch(URL, RECORDS)], [f])
    p = tmp_path / "pop.ndjson"
    write_ndjson(p, POP)
    build_snapshot(lake, reg.get(CENSUS), [raw_fetch(CENSUS_URL, POP)], [p])
    return reg, Engine(registry=reg, lake=lake, hub=None, fetch_at_run_time=False)


def _table(out: Any) -> list[dict[str, Any]]:
    assert isinstance(out, dict) and "rows" in out, out
    return [dict(zip(out["columns"], r, strict=True)) for r in out["rows"]]


def test_each_infection_is_its_own_national_series() -> None:
    reg = load_registry(ROOT)
    for label in ("Chlamydia", "Gonorrhea", "Total syphilis"):
        found = tools.series_for(reg, label, "cases", DS)
        assert len(found) == 1 and found[0][1].filters == {"sti": label}, label
    for label in ("Chlamydia", "Gonorrhea", "Primary and secondary syphilis"):
        found = tools.series_for(reg, label, "rate", DS)
        assert [s.filters for _, s in found] == [{"sti": label, "sex": "Total"}], label
    assert tools.series_for(reg, "Total syphilis", "rate", DS) == []  # no rate file for total syphilis


def test_each_sex_breakdown_binds_only_its_own_files_series() -> None:
    """The stage files and the rate files spell sex differently (Female, Male; Men, Women, Total), so each has its own
    sex breakdown, naming the metric it reads: a series is bound by its own files' breakdown only. Two breakdowns on
    one column with the same filters are refused unless each names its own metrics, none in common."""
    ds = load_registry(ROOT).get(DS)
    sem = ds.semantic
    by_metric = {s.metric: [b for b in sem.breakdowns if b.applies_to(s)] for s in sem.series}
    assert [b.metrics for b in by_metric["stage_cases"]] == [{"stage_cases": "stage_cases"}]
    assert [b.metrics for b in by_metric["published_rates"]] == [{"published_rates": "published_rates"}]
    assert by_metric["annual_cases"] == []
    shared = sem.model_dump()
    shared["breakdowns"][1]["metrics"] = {"stage_cases": "stage_cases", "published_rates": "published_rates"}
    with pytest.raises(ValueError, match="both read sex with the same filters"):
        type(sem).model_validate(shared)
    shared["breakdowns"][1]["metrics"] = {}
    with pytest.raises(ValueError, match="both read sex with the same filters"):
        type(sem).model_validate(shared)


def test_each_metric_reads_only_its_own_spreadsheets() -> None:
    """The cases file, the rate files and the stage files sit in one table: each metric names its own files, so a
    rate row never answers for a count and a stage row never for an infection's count."""
    ds = load_registry(ROOT).get(DS)
    assert ds.semantic.metric("annual_cases").filters == [f"data_file = '{CASES_FILE}'"]
    assert ds.semantic.metric("published_rates").filters == [
        f"data_file IN ('{CT_FILE}', '{GC_FILE}', '{PS_FILE}')"
    ]
    assert ds.semantic.metric("stage_cases").filters == [f"data_file IN ('{WOMEN_FILE}', '{MEN_FILE}')"]
    assert ds.entry.source.config().zip_members == [
        CASES_FILE,
        CT_FILE,
        GC_FILE,
        PS_FILE,
        WOMEN_FILE,
        MEN_FILE,
    ]


def test_gonorrhea_in_men_is_cdcs_own_rate_for_men(real: tuple[Registry, Engine]) -> None:
    reg, eng = real
    out = tools.get_series(reg, eng, condition="gonorrhea", sex="men", source_id=DS, fmt="json")
    rows = _table(out)
    assert {(r["measure"], r["value"]) for r in rows} == {("rate", 220.0)}, rows
    assert all(str(r["condition"]).endswith(", Men") for r in rows), rows
    # The national count has no sex split here, and the answer says so rather than showing it as the men's figure.
    assert any(
        "can't read" in n and "reported cases" in n and "by sex" in n and "isn't shown" in n
        for n in out["notes"]
    ), out["notes"]


def test_syphilis_in_women_is_the_womens_rate_and_stage_counts(real: tuple[Registry, Engine]) -> None:
    reg, eng = real
    rows = _table(tools.get_series(reg, eng, condition="syphilis", sex="women", source_id=DS, fmt="json"))
    assert {(r["measure"], r["value"]) for r in rows} == {("rate", 8.0), ("cases", 130), ("cases", 370)}, rows
    labels = {str(r["condition"]) for r in rows}
    assert any(
        x.startswith("Primary and secondary syphilis, rate per 100,000") and x.endswith(", Women")
        for x in labels
    )
    assert (
        "Unknown duration or late syphilis, reported cases, Female, United States (CDC STI Surveillance; 2024 provisional)"
        in labels
    )
    # No men's figure is ever shown for women.
    assert not any("men," in x.lower().replace("women,", "") for x in labels), labels


def test_syphilis_by_stage_in_men_names_the_men(real: tuple[Registry, Engine]) -> None:
    """A stage series declared for women and asked for men is named by its condition and the sex asked."""
    reg, eng = real
    rows = _table(tools.get_series(reg, eng, condition="Unknown duration or late syphilis", sex="men", source_id=DS,
                                   fmt="json"))  # fmt: skip
    assert [(r["condition"], r["value"]) for r in rows] == [
        ("Unknown duration or late syphilis, reported cases, Male, United States (CDC STI Surveillance; 2024 provisional)", 600)
    ]  # fmt: skip


def test_without_a_sex_the_rate_is_cdcs_total_row_and_the_stages_show_each_sex(
    real: tuple[Registry, Engine],
) -> None:
    reg, eng = real
    rates = _table(
        tools.get_series(reg, eng, condition="Chlamydia", measure="rate", source_id=DS, fmt="json")
    )
    assert {(str(r["year"]), r["value"]) for r in rates} == {("2023", 450.0), ("2024*", 450.0)}, rates
    stages = _table(tools.get_series(reg, eng, condition="Primary and secondary syphilis", measure="cases",
                                     source_id=DS, fmt="json"))  # fmt: skip
    assert {(str(r["condition"]).split(", ")[2], r["value"]) for r in stages} == {
        ("Female", 130),
        ("Male", 390),
    }


def test_gonorrhea_rates_in_men_route_to_this_source() -> None:
    rows = tools.suggest_datasets(load_registry(ROOT), "gonorrhea rates in men", fmt="json")
    assert isinstance(rows, dict)
    ranked = [dict(zip(rows["columns"], r, strict=True)) for r in rows["rows"]]
    # Ranked among the first, beside AtlasPlus's STI rates by sex (cdc_atlasplus_sti), and never told it can't
    # answer by sex. ("unknown", not "yes": neither declares its places yet, #223.)
    first = {r["source_id"] for r in ranked[:2]}
    assert first == {DS, "cdc_atlasplus_sti"}, ranked[:2]
    this = next(r for r in ranked if r["source_id"] == DS)
    assert this["can_answer"] != "no" and "by sex" not in this["why"], this
    assert "(rate)" in this["what_it_supports"], this
    # A national count with no sex split elsewhere is told it can't answer by sex.
    assert any(
        r["can_answer"] == "no" and "by sex" in r["why"]
        for r in ranked
        if r["source_id"] == "cdc_nndss_weekly"
    )


def test_the_count_is_read_as_published_with_the_year_as_written(real: tuple[Registry, Engine]) -> None:
    reg, eng = real
    rows = _table(
        tools.get_series(reg, eng, condition="Chlamydia", measure="cases", source_id=DS, fmt="json")
    )
    assert {(str(r["year"]), r["value"]) for r in rows} == {("2023", 1000), ("2024*", 900)}


def test_the_provisional_year_says_so_and_no_other_year_does(real: tuple[Registry, Engine]) -> None:
    """CDC's footnote mark '*' (the contract's periodMarks) is the status of the '2024*' row, and only of it."""
    reg, eng = real
    rows = {
        str(r["year"]): r
        for r in _table(
            tools.get_series(reg, eng, condition="Chlamydia", measure="cases", source_id=DS, fmt="json")
        )
    }
    assert rows["2024*"]["period_status"] == (
        "'*' = 2024 data are provisional as of August 14, 2025. (the publisher's footnote)"
    )
    assert rows["2023"]["period_status"] == "the publisher marks no provisional or final status for this row"


def test_the_national_series_is_read_for_the_united_states_with_2024_as_a_year(
    real: tuple[Registry, Engine],
) -> None:
    """The table covers the nation (no place_coverage), and '2024*' reads as 2024 with its provisional status."""
    reg, eng = real
    ds = reg.get(DS)
    s = next(x for x in ds.semantic.series if x.condition == "Chlamydia")
    got, unmatched = analysis.read_series(eng, ds, s, ["United States"], None, None)
    assert unmatched == []
    assert {(o.place, o.year, o.value) for o in got} == {
        ("United States", 2023, 1000.0),
        ("United States", 2024, 900.0),
    }
    assert [o.status for o in got if o.year == 2024] == [
        "'*' = 2024 data are provisional as of August 14, 2025. (the publisher's footnote)"
    ]
    assert [o.status for o in got if o.year == 2023] == [""]


def test_rate_trend_and_comparison_answer_for_the_united_states(real: tuple[Registry, Engine]) -> None:
    reg, eng = real
    rate = _table(analysis.get_rate(reg, eng, condition="Chlamydia", year=2024, locations=["United States"],
                                    source_id=DS, fmt="json"))  # fmt: skip
    assert rate and rate[0]["cases"] == 900 and rate[0]["population"] == 1000000, rate
    assert "provisional" in str(rate[0]["period_status"]), rate
    trend = analysis.get_trend(reg, eng, condition="Gonorrhea", location="United States", fit_on="counts",
                               source_id=DS, fmt="json")  # fmt: skip
    assert isinstance(trend, dict) and "rows" in trend and "refused" not in trend, trend
    both = analysis.compare_rates(reg, eng, condition="Chlamydia", location="United States", year=2024,
                                  other_year=2023, source_id=DS, fmt="json")  # fmt: skip
    assert isinstance(both, dict) and "rows" in both and "refused" not in both, both


def test_the_marts_provisional_label_is_the_contracts_footnote() -> None:
    """#518: the footnote is declared once, in the source contract's periodMarks. make contracts generates the
    intermediate model's year_period_mark from it (the read path's SQL), and the mart's year_status reads that
    column, so the two can never quote different footnotes."""
    import yaml

    from health_data_registry.query import period_mark_sql
    from health_data_registry.sql_quoting import quote_ident as _q
    from health_data_registry.transform_gen import derived_columns

    contract = load_registry(ROOT).get(DS).contract
    col = contract.column("year")
    assert col.period_marks
    made = {name: sql for name, _t, sql, _d in derived_columns(contract)}
    assert made["year_period_mark"] == period_mark_sql(col, _q("year"))
    mart = yaml.safe_load((ROOT / "contracts" / "models" / "fct_cdc_sti_annual.odcs.yaml").read_text())
    prop = next(p for p in mart["schema"][0]["properties"] if p["name"] == "year_status")
    rule = next(c["value"] for c in prop["customProperties"] if c["property"] == "derivedBy")
    assert rule == {
        "cases": [
            {"when": {"column": "year_period_mark", "filled": True}, "then": {"concat": ["year_period_mark"]}}
        ],
        "otherwise": "as published",
    }
    assert "August 14, 2025" not in str(rule)  # no second copy of the footnote


def test_a_state_question_is_told_the_table_is_national() -> None:
    rows = tools.suggest_datasets(load_registry(ROOT), "chlamydia cases in Michigan", fmt="json")
    assert isinstance(rows, dict)
    mine = [dict(zip(rows["columns"], r, strict=True)) for r in rows["rows"] if r[0] == DS]
    assert mine and mine[0]["can_answer"] == "no", mine


_COLS = {
    "data_file": "VARCHAR",
    "sti": "VARCHAR",
    "year": "VARCHAR",
    "sex": "VARCHAR",
    "syphilis_stage": "VARCHAR",
    "rate": "DOUBLE",
    "cases": "BIGINT",
    "document_url": "VARCHAR",
    "document_sha256": "VARCHAR",
}
_EMPTY = {"sex": None, "syphilis_stage": None, "rate": None}
_GOOD = {"data_file": CASES_FILE, "sti": "Chlamydia", "year": "2024*", **_EMPTY, "cases": 900, "document_url": URL,
         "document_sha256": PINNED}  # fmt: skip
_GOOD_RATE = {**_GOOD, "data_file": CT_FILE, "sex": "Women", "rate": 600.25, "cases": None}
_GOOD_STAGE = {
    **_GOOD,
    "data_file": WOMEN_FILE,
    "sti": None,
    "sex": "Female",
    "syphilis_stage": "Primary and secondary",
}


def _status(rows: list[dict[str, Any]], rule_id: str) -> str:
    rules = [r for r in quality.rules_for(load_registry(ROOT).get(DS).contract) if r.id == rule_id]
    assert len(rules) == 1, rule_id
    con = duckdb.connect()
    con.execute(f"CREATE TABLE t ({', '.join(f'{c} {t}' for c, t in _COLS.items())})")
    for r in rows:
        con.execute(f"INSERT INTO t VALUES ({', '.join('?' for _ in _COLS)})", [r[c] for c in _COLS])
    return str(quality.run_rules(con, "t", rules).results[0]["status"])


def test_a_load_from_another_editions_file_fails() -> None:
    """The mart reads '2024*' with this edition's footnote, so another file never loads under this contract."""
    rule = "read_from_the_2024_provisional_data_files"
    assert _status([_GOOD], rule) == "pass"
    later = "https://www.cdc.gov/sti-statistics/media/files/2026/09/STI-Surveillance-Report-2025-Provisional_data-files.zip"
    assert _status([{**_GOOD, "document_url": later}], rule) == "fail"
    # The same address with changed bytes (CDC finalising 2024 in place) fails too, and so does a near-miss address.
    assert _status([{**_GOOD, "document_sha256": "1" * 64}], rule) == "fail"
    assert _status([{**_GOOD, "document_url": URL.replace("_data-files", "Xdata-files")}], rule) == "fail"


def test_a_repeated_infection_and_year_fails() -> None:
    rule = "one_row_per_file_sti_year_sex_and_stage"
    assert _status([_GOOD, _GOOD_RATE, _GOOD_STAGE, {**_GOOD_RATE, "sex": "Men"}], rule) == "pass"
    assert _status([_GOOD, _GOOD], rule) == "fail"
    assert _status([_GOOD_STAGE, _GOOD_STAGE], rule) == "fail"


@pytest.mark.parametrize(
    "row",
    [
        {**_GOOD, "rate": 1.0},  # a rate on the cases file's row
        {**_GOOD_RATE, "cases": 5},  # a count on a rate row
        {**_GOOD_STAGE, "sti": "Total syphilis"},  # an STI on a stage file's row
        {
            **_GOOD,
            "data_file": "Public Spreadsheets/Another (US 2015-2024).xlsx",
        },  # a file the contract doesn't read
    ],
)
def test_a_row_outside_its_files_layout_fails(row: dict[str, Any]) -> None:
    assert _status([_GOOD, _GOOD_RATE, _GOOD_STAGE], "each_file_fills_its_own_fields") == "pass"
    assert _status([row], "each_file_fills_its_own_fields") == "fail"
    assert _status([row], "each_file_has_the_values_it_always_fills") == "pass"


@pytest.mark.parametrize(
    "row",
    [
        {**_GOOD, "cases": None},  # a cases row with no count
        {**_GOOD, "sti": None},  # a count with no infection
        {**_GOOD_RATE, "sex": None},  # a rate with no sex
        {**_GOOD_RATE, "rate": None},
        {**_GOOD_STAGE, "syphilis_stage": None},  # a stage row with no stage
        {**_GOOD_STAGE, "sex": None},
    ],
)
def test_a_blank_published_cell_only_warns(row: dict[str, Any]) -> None:
    """A gap is shown and reported, never a failed build: no error-severity rule of the contract fails on it."""
    rules = quality.rules_for(load_registry(ROOT).get(DS).contract)
    errors = {r.id for r in rules if r.severity == "error" and r.kind == "sql"}
    assert _status([_GOOD, _GOOD_RATE, _GOOD_STAGE], "each_file_has_the_values_it_always_fills") == "pass"
    # Beside a filled row of each file, and twice: two blanks are two gaps, never one key repeated.
    blank = row | {"year": "2019"}
    sent = [_GOOD, _GOOD_RATE, _GOOD_STAGE, blank, *([blank] if _blank_label(row) else [])]
    assert _status(sent, "each_file_has_the_values_it_always_fills") == "warn"
    assert {i: _status(sent, i) for i in errors} == dict.fromkeys(errors, "pass")


def _blank_label(row: dict[str, Any]) -> bool:
    """Whether the row lacks a label its own file always has (a stage file has no infection, a cases file no sex)."""
    good = next(g for g in (_GOOD, _GOOD_RATE, _GOOD_STAGE) if g["data_file"] == row["data_file"])
    return any(good[c] is not None and row[c] is None for c in ("sti", "sex", "syphilis_stage"))


def test_a_file_whose_figures_are_all_blank_fails_as_a_changed_layout() -> None:
    assert _status([_GOOD, _GOOD_RATE], "no_file_loses_a_whole_column") == "pass"
    assert _status([_GOOD, {**_GOOD_RATE, "rate": None}], "no_file_loses_a_whole_column") == "fail"


def test_a_repeated_key_still_fails() -> None:
    assert _status([_GOOD, _GOOD], "one_row_per_file_sti_year_sex_and_stage") == "fail"


@pytest.mark.parametrize(
    "row",
    [
        {**_GOOD_RATE, "sti": "Gonorrhea"},  # gonorrhea in the chlamydia file
        {**_GOOD_RATE, "sex": "Female"},  # a stage file's sex label in a rate file
        {**_GOOD_STAGE, "sex": "Male"},  # a man in the women's file
        {**_GOOD_STAGE, "data_file": MEN_FILE},  # a woman in the men's file
        {**_GOOD, "sti": "Primary and secondary syphilis"},  # a rate file's infection in the cases file
    ],
)
def test_a_label_outside_its_file_fails(row: dict[str, Any]) -> None:
    rule = "each_file_holds_its_own_labels"
    ok = [_GOOD, _GOOD_RATE, _GOOD_STAGE, {**_GOOD_STAGE, "data_file": MEN_FILE, "sex": "Male"}]
    assert _status(ok, rule) == "pass"
    assert _status([row], rule) == "fail"


def test_stage_counts_answer_a_question_that_asks_for_stages(real: tuple[Registry, Engine]) -> None:
    """A stage's figure is not the infection's: a plain 'syphilis in women' is never given the primary and secondary
    rate or a stage count as syphilis's, and is told where they are; 'syphilis rate' in women gets CDC's rate of
    primary and secondary syphilis for women, named as that stage; 'syphilis by stage' gets the stage counts."""
    reg, eng = real
    plain = tools.get_series(reg, eng, condition="syphilis", sex="women", fmt="json")
    assert isinstance(plain, dict) and "for everyone, not for the group asked" in plain["notes"][0], plain
    assert {r["measure"] for r in _table(plain)} == {"cases"}
    hints = [n for n in plain["notes"] if n.startswith("What is held")]
    assert any(
        "Primary and secondary syphilis, rate" in n and "ask for 'syphilis rate'" in n for n in hints
    ), hints
    assert any("ask for 'syphilis stage'" in n for n in hints), hints
    everyone = tools.get_series(reg, eng, condition="syphilis", fmt="json")
    assert {(r["measure"], r["value"]) for r in _table(everyone) if r["source_id"] == DS} == {("cases", 200)}
    assert any("ask for 'syphilis rate'" in n for n in everyone["notes"]), everyone["notes"]
    rate = [r for r in _table(tools.get_series(reg, eng, condition="syphilis rate", sex="women", fmt="json"))
            if r["source_id"] == DS]  # fmt: skip
    assert [(r["measure"], r["value"]) for r in rate] == [("rate", 8.0)], rate
    assert str(rate[0]["condition"]).startswith("Primary and secondary syphilis, rate per 100,000"), rate
    staged = [r for r in _table(tools.get_series(reg, eng, condition="syphilis by stage", sex="women", fmt="json"))
              if r["source_id"] == DS]  # fmt: skip
    assert {(str(r["condition"]).split(",")[0], r["value"]) for r in staged} == {
        ("Primary and secondary syphilis", 8.0),  # CDC's rate for women of that stage
        ("Primary and secondary syphilis", 130),
        ("Unknown duration or late syphilis", 370),
    }, staged


def test_a_stage_row_has_one_name_asked_by_sex_or_not(real: tuple[Registry, Engine]) -> None:
    """The same row names its sex as CDC's file does, whether the question asks for a sex or not."""
    reg, eng = real
    unasked = _table(tools.get_series(reg, eng, condition="Unknown duration or late syphilis", source_id=DS,
                                      fmt="json"))  # fmt: skip
    asked = _table(tools.get_series(reg, eng, condition="Unknown duration or late syphilis", sex="women",
                                    source_id=DS, fmt="json"))  # fmt: skip
    women = [r["condition"] for r in unasked if r["value"] == 370]
    assert women == [r["condition"] for r in asked] and women and ", Female," in women[0], (unasked, asked)


def test_a_stage_count_of_one_sex_gets_no_rate_over_everyone(real: tuple[Registry, Engine]) -> None:
    """A stage count is of women or of men only, and no population of either is loaded: no rate per 100,000 is
    worked out over the whole population, and the answer says why."""
    reg, eng = real
    out = analysis.get_rate(reg, eng, condition="Primary and secondary syphilis", year=2023,
                            locations=["United States"], fmt="json")  # fmt: skip
    rows = [r for r in _table(out) if r["case_source"] == DS]
    assert {r["cases"] for r in rows} == {130, 390}, rows
    assert all(r["rate_per_100k"] is None for r in rows), rows
    assert all("one group only" in str(r["flags"]) for r in rows), rows
    # Asked of this source, the answer is CDC's own rate of the stage, as published.
    own = _table(analysis.get_rate(reg, eng, condition="Primary and secondary syphilis", year=2023,
                                   locations=["United States"], source_id=DS, fmt="json"))  # fmt: skip
    assert [r["value"] for r in own] == [15.5], own
    stages = analysis.get_rate(reg, eng, condition="Unknown duration or late syphilis", year=2023,
                               locations=["United States"], source_id=DS, fmt="json")  # fmt: skip
    assert isinstance(stages, dict) and stages.get("refused") == "no_population_by_group", stages


def test_sex_words_never_make_this_source_match_a_topic() -> None:
    """'women' and 'men' say who a figure is for (subgroup_words), not what it is about: a question about HIV in
    another country that asks about women and men never ranks this US STI source higher for those words."""
    reg = load_registry(ROOT)

    def ranked(topic: str) -> list[str]:
        out = tools.search_datasets(reg, topic=topic, limit=20, fmt="json")
        assert isinstance(out, dict) and "rows" in out, out
        return [r[0] for r in out["rows"]]

    plain = "new HIV infections in South Africa"
    with_sex = ranked(plain + ", for women and men")
    assert with_sex == ranked(plain), with_sex
    out = tools.search_datasets(reg, topic="syphilis in women", limit=20, fmt="json")
    assert isinstance(out, dict) and "rows" in out, out
    why = next(dict(zip(out["columns"], r, strict=True))["why_it_fits"] for r in out["rows"] if r[0] == DS)
    assert "women" not in str(why).split(";")[0], why


def test_men_and_women_compare_in_the_provisional_year(real: tuple[Registry, Engine]) -> None:
    # Live 0.1.6 said "No published figures" for 2024: the year is printed '2024*' and was not read as 2024.
    reg, eng = real
    both = analysis.compare_rates(reg, eng, condition="Chlamydia", location="United States", year=2024,
                                  group_by="sex", group="Men", other_group="Women", source_id=DS, fmt="json")  # fmt: skip
    values = [r["estimate"] for r in _table(both) if str(r["what"]).startswith("the United States")]
    assert values == [300.5, 600.25], both
