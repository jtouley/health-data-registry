"""The WHO GHO indicator sources added together (malaria, measles, hepatitis B, tuberculosis, antiretroviral
coverage and bloodstream resistance), each through the real catalog.

WHO's terms forbid keeping a copy, so each is read live: here a fake publisher answers in memory with synthetic
OData rows (made-up numbers, WHO's field names and codes), and nothing is written to disk.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import duckdb
import pytest

from health_data_registry import analysis, live, tools
from health_data_registry.query import Engine
from health_data_registry.registry import COUNT_KINDS, Registry, load_registry
from health_data_registry.store import RawFetch

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests" / "fixtures" / "transform" / "raw_records"
# Every source this module covers, and the value column's bounds where WHO publishes them.
SOURCES = (
    "who_gho_malaria_deaths",
    "who_gho_malaria_incidence",
    "who_gho_measles_cases",
    "who_gho_mcv1_coverage",
    "who_gho_mcv2_coverage",
    "who_gho_hbsag_under5",
    "who_gho_tb_deaths",
    "who_gho_tb_treatment_coverage",
    "who_gho_art_coverage",
    "who_gho_amr_ecoli_3gc",
    "who_gho_amr_mrsa",
    "who_gho_hbv_new_infections",
    "who_gho_hcv_new_infections",
    "who_gho_hepatitis_bc_deaths",
    "who_gho_dtp3_coverage",
    "who_gho_hepb3_coverage",
    "who_gho_gonorrhoea_resistance",
    "who_gho_gonorrhoea_isolates_tested",
    "who_gho_rr_tb_incidence",
    "who_gho_rr_tb_testing_new",
    "who_gho_rr_tb_treatment_success",
    "who_gho_pertussis_cases",
    "who_gho_diphtheria_cases",
    "who_gho_yellow_fever_cases",
    "who_gho_leprosy_new_cases",
    "who_gho_congenital_syphilis_cases",
    "who_gho_rabies_deaths",
    "who_gho_hpv_coverage",
    "who_gho_pcv_coverage",
    "who_gho_hib3_coverage",
)
PROV = live.LiveProvenance("live-20260101T000000Z-test", ("a" * 64,))


@pytest.fixture(scope="module")
def who_registry() -> Registry:
    return load_registry(ROOT)


def _synthetic(ds: str) -> list[dict[str, Any]]:
    (path,) = (FIXTURES / ds).glob("*.ndjson")
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def _number(text: str | None) -> float | None:
    return None if text is None else float(text)


def _engine(who_registry: Registry, lake: Path, ds: str, rows: list[dict[str, Any]]) -> Engine:
    url = who_registry.get(ds).entry.source.api_url

    def get(asked: str) -> RawFetch:
        assert asked.startswith(url), asked
        body = json.dumps({"value": rows}).encode()
        return RawFetch(
            url=asked, content=body, sha256="0" * 64, retrieved_at=datetime(2026, 12, 25, tzinfo=UTC)
        )

    return Engine(registry=who_registry, lake=lake, hub=None, fetch_at_run_time=True, getter=get)


def _rules(who_registry: Registry, ds: str, rows: list[dict[str, Any]]) -> dict[str, str]:
    got = live.load_live(duckdb.connect(), who_registry.get(ds), rows, provenance=PROV)
    assert not got.quality.rule_errors, got.quality.rule_errors
    assert got.staging.row_count == len(rows)  # every row is kept, whatever a check says
    return {str(r["test"]): str(r["status"]) for r in got.quality.results}


@pytest.mark.parametrize("ds", SOURCES)
def test_read_live_with_whos_terms_and_never_stored(who_registry: Registry, tmp_path: Path, ds: str) -> None:
    entry = who_registry.get(ds)
    assert entry.entry.tier == "live" and not entry.entry.licence.redistribution and not entry.entry.hosted
    rows = _synthetic(ds)
    eng = _engine(who_registry, tmp_path / "lake", ds, rows)
    series = entry.semantic.series[0]  # one condition; a source may read it as several series (antibiotics)
    out = tools.get_series(
        who_registry, eng, condition=series.condition, locations=["AAA"], source_id=ds, fmt="json"
    )
    assert isinstance(out, dict), out
    got = [dict(zip(out["columns"], r, strict=True)) for r in out["rows"]]
    mine = sorted((int(r["TimeDim"]), float(r["NumericValue"])) for r in rows if r["SpatialDim"] == "AAA")
    assert sorted((r["year"], r["value"]) for r in got) == mine
    if "low" in entry.contract.column_names:
        assert sorted((str(r["lower"]), str(r["upper"])) for r in got) == sorted(
            (str(_number(r["Low"])), str(_number(r["High"]))) for r in rows if r["SpatialDim"] == "AAA"
        )
    notes = " ".join(out["notes"])
    assert "Terms and Conditions for datasets" in notes and "not stored" in notes
    assert not list((tmp_path / "lake").rglob("*"))


@pytest.mark.parametrize("ds", SOURCES)
def test_each_rule_passes_clean_rows_and_fails_on_the_row_it_names(who_registry: Registry, ds: str) -> None:
    rows = _synthetic(ds)
    clean = _rules(who_registry, ds, rows)
    grain = next(t for t in clean if t.startswith("one_row_per_place_and_year"))
    assert clean[grain] == clean["value_not_negative"] == clean["indicator_is_the_one_asked_for"] == "pass"
    assert _rules(who_registry, ds, [*rows, rows[0]])[grain] == "fail"
    bad = _rules(
        who_registry,
        ds,
        [*rows, {**rows[0], "TimeDim": "1900", "NumericValue": "-1", "IndicatorCode": "OTHER"}],
    )
    assert bad["value_not_negative"] == bad["indicator_is_the_one_asked_for"] == "fail"


def test_a_measles_row_with_no_number_is_kept_and_is_not_zero(who_registry: Registry, tmp_path: Path) -> None:
    ds = "who_gho_measles_cases"
    eng = _engine(who_registry, tmp_path / "lake", ds, _synthetic(ds))
    out = tools.get_series(
        who_registry, eng, condition="WHS3_62", locations=["CCC"], source_id=ds, fmt="json"
    )
    assert isinstance(out, dict), out
    assert [dict(zip(out["columns"], r, strict=True))["value"] for r in out["rows"]] == [None]


@pytest.mark.parametrize(
    ("question", "ds"),
    [
        ("malaria incidence in Kenya", "who_gho_malaria_incidence"),
        ("measles cases in India by year", "who_gho_measles_cases"),
        ("MRSA bloodstream infections in other countries", "who_gho_amr_mrsa"),
        ("antiretroviral therapy coverage in South Africa", "who_gho_art_coverage"),
        ("gonorrhoea resistance to azithromycin", "who_gho_gonorrhoea_resistance"),
        ("new hepatitis C infections in Egypt", "who_gho_hcv_new_infections"),
        ("whooping cough cases in the United Kingdom", "who_gho_pertussis_cases"),
        ("diphtheria cases in Nigeria", "who_gho_diphtheria_cases"),
        ("yellow fever cases in Africa", "who_gho_yellow_fever_cases"),
        ("leprosy new cases in India", "who_gho_leprosy_new_cases"),
        ("human rabies deaths in the Philippines", "who_gho_rabies_deaths"),
        ("HPV vaccine coverage in Rwanda", "who_gho_hpv_coverage"),
        ("pneumococcal vaccine coverage in Nigeria", "who_gho_pcv_coverage"),
        ("Hib vaccine coverage in Ethiopia", "who_gho_hib3_coverage"),
    ],
)
def test_a_plain_question_finds_the_source(who_registry: Registry, question: str, ds: str) -> None:
    text = tools.search_datasets(who_registry, topic=question)
    assert isinstance(text, str)
    assert ds in text


# One made-up bad row per rule that can fail, as changes to a clean country row (or a region row, or two rows).
BAD_ROWS = {
    "place_kind_is_one_whos_data_had": {"SpatialDimType": "CITY", "TimeDim": "1901"},
    "country_code_is_three_letters": {"SpatialDim": "Aaa1", "TimeDim": "1901"},
    "region_code_is_a_who_region": {"SpatialDimType": "REGION", "SpatialDim": "XXX", "TimeDim": "1901"},
    "percentage_not_above_100": {"NumericValue": "101", "TimeDim": "1901"},
    "bounds_hold_the_value": {"Low": "9999", "TimeDim": "1901"},
    "bounds_given_together": {"High": None, "TimeDim": "1901"},
    "age_group_is_the_one_the_series_reads": {"Dim1": "AGEGROUP_OTHER", "TimeDim": "1901"},
    "data_nature_is_one_the_series_read": {"Dim1": "DATANATURE_OTHER", "TimeDim": "1901"},
    "antibiotic_is_one_the_series_read": {"Dim1": "ANTIBIOTIC_OTHER", "TimeDim": "1901"},
    "row_covers_one_year": {"TimeDimensionValue": "1900-1901", "TimeDim": "1901"},
}


@pytest.mark.parametrize("ds", SOURCES)
def test_every_range_code_and_interval_rule_can_fail(who_registry: Registry, ds: str) -> None:
    rows = _synthetic(ds)
    clean = _rules(who_registry, ds, rows)
    declared = sorted(set(BAD_ROWS) & set(clean))
    assert "place_kind_is_one_whos_data_had" in declared and "country_code_is_three_letters" in declared
    for rule in declared:
        # The fixtures hold a pooled row, as WHO sends some, so that rule fires on them already.
        assert clean[rule] == ("warn" if rule == "row_covers_one_year" else "pass"), rule
        got = _rules(who_registry, ds, [*rows, {**rows[0], **BAD_ROWS[rule]}])
        assert got[rule] in ("fail", "warn"), (rule, got[rule])
    empty = _rules(who_registry, ds, [{**r, "NumericValue": None, "Low": None, "High": None} for r in rows])
    assert empty["some_values_present"] == "fail"


# How clinicians ask, and what each phrase must and must not reach (the review of #1162).
@pytest.mark.parametrize(
    ("asked", "sources"),
    [
        ("HIV deaths", []),
        ("rabies deaths", ["who_gho_rabies_deaths"]),
        ("Hansen disease", ["who_gho_leprosy_new_cases"]),
        ("congenital syphilis", ["who_gho_congenital_syphilis_cases"]),
        ("HIV mortality", []),
        ("TB deaths", ["who_gho_tb_deaths"]),
        ("TB coverage", ["who_gho_tb_treatment_coverage"]),
        ("hepatitis A prevalence", []),
        ("hepatitis A antigen", []),
        ("hepatitis B prevalence", ["who_gho_hbsag_under5"]),
        ("hepatitis B", ["who_gho_hbv_new_infections"]),
        ("MCV1 coverage", ["who_gho_mcv1_coverage"]),
        ("MCV2 coverage", ["who_gho_mcv2_coverage"]),
        ("childhood measles vaccination", ["who_gho_mcv1_coverage", "who_gho_mcv2_coverage"]),
        ("measles", ["who_gho_measles_cases"]),
        ("HIV treatment coverage", ["who_gho_art_coverage"]),
        ("ART coverage", ["who_gho_art_coverage"]),
        ("malaria", ["who_gho_malaria_incidence"]),
        ("DTP3 coverage", ["who_gho_dtp3_coverage"]),
        ("HepB3 coverage", ["who_gho_hepb3_coverage"]),
        ("acute hepatitis B", []),
        ("gonorrhea azithromycin resistance", ["who_gho_gonorrhoea_resistance"]),
        ("rifampin-resistant tuberculosis", ["who_gho_rr_tb_incidence", "who_gho_rr_tb_treatment_success"]),
        ("RR-TB", ["who_gho_rr_tb_incidence", "who_gho_rr_tb_treatment_success"]),
        ("tuberculosis treatment success", []),
    ],
)
def test_a_phrase_reaches_what_it_names_and_nothing_else(
    who_registry: Registry, asked: str, sources: list[str]
) -> None:
    found = {ds.id for ds, _ in tools.series_for(who_registry, asked) if ds.id in SOURCES}
    assert sorted(found) == sources


def test_only_a_reported_count_is_typed_as_a_count(who_registry: Registry) -> None:
    """A count gets an interval worked out from the number of events, which would stand in for WHO's own range on a
    modelled figure. Only figures national authorities reported are counts."""
    counts = {
        ds.id
        for ds in who_registry
        if ds.id.startswith("who_gho_") and any(m.kind in COUNT_KINDS for m in ds.semantic.measures)
    }
    reported = (
        "measles_cases",
        "pertussis_cases",
        "diphtheria_cases",
        "yellow_fever_cases",
        "leprosy_new_cases",
    )
    assert counts == {f"who_gho_{n}" for n in (*reported, "congenital_syphilis_cases", "rabies_deaths")}


def test_malaria_deaths_keep_whos_own_range_in_a_rate_question(
    who_registry: Registry, tmp_path: Path
) -> None:
    ds = "who_gho_malaria_deaths"
    rows = _synthetic(ds)
    eng = _engine(who_registry, tmp_path / "lake", ds, rows)
    mine = next(r for r in rows if r["SpatialDim"] == "AAA" and r["Low"] is not None)
    out = analysis.get_rate(
        who_registry,
        eng,
        condition=who_registry.get(ds).semantic.series[0].condition,
        year=int(mine["TimeDim"]),
        locations=["AAA"],
        source_id=ds,
        fmt="json",
    )
    assert isinstance(out, dict), out
    (got,) = [dict(zip(out["columns"], r, strict=True)) for r in out["rows"]]
    assert (float(got["lower_95"]), float(got["upper_95"])) == (float(mine["Low"]), float(mine["High"]))


def test_a_shared_word_alone_is_not_called_vaccination_coverage(who_registry: Registry) -> None:
    text = tools.suggest_datasets(who_registry, "HIV treatment coverage in South Africa")
    assert isinstance(text, str)
    mine = [line for line in text.splitlines() if line.startswith("who_gho_tb_treatment_coverage,")]
    assert all("vaccination coverage" not in line for line in mine)


@pytest.mark.parametrize("asked", ["malaria deths", "tuberculosis deths"])
def test_a_misspelt_question_is_still_offered_the_death_series(who_registry: Registry, asked: str) -> None:
    offered = tools.near_spellings(who_registry, asked)
    assert any("death" in label.lower() for label in offered), offered


def test_malaria_deaths_can_be_asked_for_by_measure(who_registry: Registry) -> None:
    found = {ds.id for ds, _ in tools.series_for(who_registry, "malaria", measure="deaths")}
    assert "who_gho_malaria_deaths" in found
    (_, s), *_ = tools.series_for(who_registry, "malaria deaths", source_id="who_gho_malaria_deaths")
    assert s.gbd_measure(who_registry.words.gbd_measure_for_series_measure) == "deaths"


@pytest.mark.parametrize(
    ("ds", "asked", "said"),
    [
        ("who_gho_congenital_syphilis_cases", "congenital syphilis", "stillbirths"),
        ("who_gho_gonorrhoea_resistance", "gonorrhoea ciprofloxacin resistance", "covers 2021-2022"),
    ],
)
def test_what_who_says_about_a_row_comes_with_its_figure(
    who_registry: Registry, tmp_path: Path, ds: str, asked: str, said: str
) -> None:
    eng = _engine(who_registry, tmp_path / "lake", ds, _synthetic(ds))
    out = tools.get_series(who_registry, eng, condition=asked, source_id=ds, fmt="json")
    assert isinstance(out, dict), out
    flags = [str(r[out["columns"].index("flag")]) for r in out["rows"]]
    assert any(said in f for f in flags) and "covers 2022" not in " ".join(flags), out


def test_a_question_asking_both_acute_and_chronic_hepatitis_b_keeps_chronic(who_registry: Registry) -> None:
    found = tools.series_for(who_registry, "acute and chronic hepatitis B")
    assert any("chronic" in s.condition.lower() for _, s in found), found
