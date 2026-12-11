"""cdc_outpatient_antibiotic_rx (CDC's ARPSP IQVIA Antibiotic Use, outpatient antibiotic prescriptions dispensed per
1,000 population) through the real catalog.

A covariate (hard rule 11, ADR 0019): set beside an infectious-disease answer for the same state and year, never an
answer of its own and never a denominator. Built from IQVIA's commercial data with no reuse terms stated, so it is
read live and never stored (hard rule 10, ADR 0009): here a fake data.cdc.gov answers in memory with synthetic rows
(made-up rates; CDC's field names and labels), and nothing is written to disk.
"""

from __future__ import annotations

import csv
import io
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import duckdb
import pytest

from health_data_registry import tools, transform_gen
from health_data_registry.crawl import LiveOnly, refresh_dataset
from health_data_registry.live import load_live
from health_data_registry.query import Engine
from health_data_registry.registry import Registry, RegistryError, _check_covariate, load_registry
from health_data_registry.store import RawFetch

ROOT = Path(__file__).resolve().parents[1]
DS = "cdc_outpatient_antibiotic_rx"
URL = "https://data.cdc.gov/resource/533q-q3rp.json"
PROV = ("live-20260101T000000Z-test", "b" * 64)
ALL = ("All ages", "All Sexes (total)")


def _row(
    cls: str, year: int, place: str, rate: float | None, age: str = ALL[0], sex: str = ALL[1]
) -> dict[str, str]:
    """One record as Socrata sends it: every value text, and no rate key at all where CDC left it empty."""
    r = {"antibiotic_class": cls, "year": str(year), "location": place, "age": age, "sex": sex}
    return r if rate is None else {**r, "rate": f"{rate:.1f}"}


NATIONAL_CLASSES = {
    "Penicillins": 200.0, "Macrolides": 140.0, "Cephalosporins": 120.0, "Fluoroquinolones": 50.0,
    "B-lactams increased activity": 80.0, "Tetracycline": 60.0, "Trimethoprim-sulfamethoxazole": 40.0,
    "Urinary anti-infectives": 30.0, "Lincosamides": 20.0, "Other": 10.0,
}  # fmt: skip
ROWS = [
    _row("All classes", 2023, "Michigan", 801.0),
    _row("Penicillins", 2023, "Michigan", 190.0),
    _row("Fluoroquinolones", 2023, "Michigan", 45.0),
    _row("All classes", 2024, "Michigan", 812.0),
    _row("All classes", 2024, "Oregon", 446.0),
    _row("All classes", 2024, "District Of Columbia", 702.0),
    _row("All classes", 2024, "National", 751.0),
    *[_row(c, 2024, "National", v) for c, v in NATIONAL_CLASSES.items()],
    _row("All classes", 2024, "National", 680.0, age="0-19"),
    _row("Other", 2024, "National", 0.0, age="0-19"),
    _row("All classes", 2024, "National", 900.0, sex="Female"),
    _row("All classes", 2024, "National", None, age="20+", sex="Male"),
]


def _get(rows: list[dict[str, str]]) -> Any:
    def get(url: str) -> RawFetch:
        assert url.startswith(URL), url
        body = json.dumps(rows).encode()
        return RawFetch(
            url=url, content=body, sha256="0" * 64, retrieved_at=datetime(2026, 12, 11, tzinfo=UTC)
        )

    return get


@pytest.fixture
def live(tmp_path: Path) -> tuple[Registry, Engine, Path]:
    reg = load_registry(ROOT)
    lake = tmp_path / "lake"
    return reg, Engine(registry=reg, lake=lake, hub=None, fetch_at_run_time=True, getter=_get(ROWS)), lake


def _csv(out: Any) -> list[dict[str, str]]:
    text = out if isinstance(out, str) else out.render("csv")
    return list(csv.DictReader(line for line in io.StringIO(text) if not line.startswith("#")))


def _loaded(rows: list[dict[str, str]]) -> tuple[duckdb.DuckDBPyConnection, Any]:
    con = duckdb.connect()
    return con, load_live(con, load_registry(ROOT).get(DS), rows, provenance=PROV)


def _statuses(rows: list[dict[str, str]]) -> dict[str, str]:
    _, got = _loaded(rows)
    assert not got.quality.rule_errors, got.quality.rule_errors
    return {str(r["test"]): str(r["status"]) for r in got.quality.results}


# ---------------------------------------------------------------------------------------- a covariate, read live


def test_the_catalog_entry_is_a_covariate_with_no_series_and_no_conditions() -> None:
    ds = load_registry(ROOT).get(DS)
    assert ds.entry.research_areas == ["covariate"]
    assert not ds.entry.id_areas and not ds.entry.conditions.labels and not ds.entry.gbd.causes
    assert not ds.semantic.series and not ds.semantic.generic_series
    # Rates read as published: no metric sums them, and none leaves out a total row without a word.
    assert {m.kind for m in ds.semantic.measures} == {"rate"}
    assert {m.aggregation for m in ds.semantic.metrics} == {"none"}
    assert all(m.exclude_total_rows is False for m in ds.semantic.metrics)


@pytest.mark.parametrize(
    "change", [{"research_areas": ["covariate", "infectious_disease"]}, {"id_areas": ["hais_amr"]}]
)
def test_a_covariate_that_reaches_for_a_disease_area_is_refused(change: dict[str, Any]) -> None:
    ds = load_registry(ROOT).get(DS)
    with pytest.raises(RegistryError, match="hard rule 11"):
        _check_covariate(ds.entry.model_copy(update=change), ds.semantic)


def test_a_covariate_with_a_series_or_conditions_is_refused() -> None:
    reg = load_registry(ROOT)
    ds = reg.get(DS)
    census = reg.get("census_county_pop").semantic
    with pytest.raises(RegistryError, match="no series"):
        _check_covariate(ds.entry, ds.semantic.model_copy(update={"series": census.series}))
    labelled = ds.entry.conditions.model_copy(update={"labels": ["Antibiotic use"], "source": "made up"})
    with pytest.raises(RegistryError, match="no conditions"):
        _check_covariate(ds.entry.model_copy(update={"conditions": labelled}), ds.semantic)


def test_read_live_never_stored_and_its_models_run_only_in_memory(tmp_path: Path) -> None:
    """IQVIA-derived data with no reuse terms: never in the lake or a release (hard rule 10). Its staging,
    intermediate and mart models are generated but switched off on the lake; they run in memory on each read."""
    reg = load_registry(ROOT)
    ds = reg.get(DS)
    assert ds.entry.tier == "live" and not ds.entry.licence.redistribution and not ds.entry.hosted
    names = {f"stg_{DS}", f"int_{DS}", f"fct_{DS}"}
    assert {p.stem for p in transform_gen.generate(reg) if p.suffix == ".sql"} >= names
    assert transform_gen.live_model_names(reg) >= names
    assert DS not in {d.id for d in transform_gen.stored(reg)}
    lake = tmp_path / "lake"
    with pytest.raises(LiveOnly, match="no copy is ever stored"):
        refresh_dataset(ds, lake, _get(ROWS), max_rows=200)
    assert not lake.exists() or not any(lake.rglob("*"))


# ---------------------------------------------------------------------------------- never an answer on its own


def test_a_prescribing_question_on_its_own_is_told_it_needs_a_disease() -> None:
    reg = load_registry(ROOT)
    rows = {
        r["source_id"]: r
        for r in _csv(tools.suggest_datasets(reg, "outpatient antibiotic prescribing rate in Michigan"))
    }
    assert rows[DS]["can_answer"] == "no"
    assert "a covariate" in rows[DS]["why"] and "never answers on its own" in rows[DS]["why"]


def test_a_covariate_is_never_yes_unless_a_disease_source_beside_it_is() -> None:
    """A question that names no disease leaves cdc_nndss_weekly (which doesn't declare its places, #223) unknown,
    and the covariate unknown beside it: never 'yes', and always said to be no answer on its own."""
    reg = load_registry(ROOT)
    for question in (
        "Is antibiotic prescribing higher in Mississippi than in Oregon?",
        "C. difficile and resistant infections are higher in this state: is outpatient antibiotic prescribing higher there too?",
    ):
        rows = {r["source_id"]: r for r in _csv(tools.suggest_datasets(reg, question))}
        diseases = [s for s, r in rows.items() if s != DS and r["can_answer"] == "yes"]
        assert rows[DS]["can_answer"] != "yes" or diseases, question
        assert "a covariate" in rows[DS]["why"] and "on its own" in rows[DS]["why"], question


def test_beside_a_resistant_infection_question_it_is_named_beside_the_disease_source() -> None:
    rows = {
        r["source_id"]: r
        for r in _csv(
            tools.suggest_datasets(
                load_registry(ROOT),
                "MRSA in Michigan: is outpatient antibiotic prescribing higher there too?",
            )
        )
    }
    assert rows["cdc_nhsn_ar_hai"]["can_answer"] in ("yes", "unknown")
    assert rows[DS]["can_answer"] != "yes" or rows["cdc_nhsn_ar_hai"]["can_answer"] == "yes"
    assert "beside cdc_nhsn_ar_hai" in rows[DS]["why"] and "a covariate" in rows[DS]["why"]


def test_search_datasets_qualifies_it_as_never_its_own_topic() -> None:
    out = tools.search_datasets(load_registry(ROOT), topic="antibiotic prescribing", fmt="json")
    assert isinstance(out, dict)
    row = next(r for r in out["rows"] if r[0] == DS)
    assert row[5].startswith("a covariate, read beside an infectious-disease rate for the same places")
    assert any("answers no question on its own" in n for n in out["notes"])


def test_describe_dataset_says_it_is_a_covariate_read_live_and_never_a_denominator() -> None:
    text = tools.describe_dataset(load_registry(ROOT), DS)
    assert isinstance(text, str)
    assert "this is a covariate. It describes places" in text and "hard rule" not in text
    assert "never as the denominator of a rate" in text and "read live" in text
    assert "prescribing clinician" in text  # the caveat on whose state it is


def test_get_series_never_answers_from_the_covariate(live: tuple[Registry, Engine, Path]) -> None:
    reg, eng, _ = live
    out = tools.get_series(reg, eng, condition="antibiotic", locations=["Michigan"], source_id=DS, fmt="json")
    assert isinstance(out, dict) and out.get("refused"), out
    assert not out.get("rows")


# --------------------------------------------------------------------------- every row and flag, as CDC sent it


def test_every_row_kept_with_its_status_and_total_flag_and_no_rate_filled() -> None:
    con, got = _loaded(ROWS)
    assert got.staging.row_count == len(ROWS)
    rows = con.execute(
        f'SELECT antibiotic_class, year, location, age, sex, rate, rate_status, is_total_row, place_level FROM "{DS}"'
    ).fetchall()
    assert len(rows) == len(ROWS)
    by = {(r[0], r[1], r[2], r[3], r[4]): r[5:] for r in rows}
    missing = "not published: CDC gives no rate and no reason for this row"
    assert by[("All classes", 2024, "National", "20+", "Male")] == (
        None,
        missing,
        True,
        "nation",
    )  # all classes
    assert by[("Other", 2024, "National", "0-19", "All Sexes (total)")] == (0.0, "published", True, "nation")
    assert by[("Penicillins", 2023, "Michigan", *ALL)] == (190.0, "published", False, "state")
    assert by[("All classes", 2024, "District Of Columbia", *ALL)] == (702.0, "published", True, "state")
    assert {r[0] for r in con.execute(f'SELECT snapshot_id FROM "{DS}"').fetchall()} == {PROV[0]}
    assert all(r["status"] == "pass" for r in got.quality.results), got.quality.results


def test_state_rates_read_as_published_with_cdcs_terms_and_never_summed(
    live: tuple[Registry, Engine, Path],
) -> None:
    _, eng, lake = live
    out = eng.query_metric(
        DS,
        "outpatient_antibiotic_rx_rate",
        filters={"place": ["Michigan", "Oregon"]},
        group_by=["place", "year"],
    )
    assert "sum(" not in out["sql"].lower()
    at = {c: i for i, c in enumerate(out["columns"])}
    got = sorted((r[at["place"]], r[at["year"]], r[at["outpatient_antibiotic_rx_rate"]]) for r in out["rows"])
    assert got == [("Michigan", 2023, 801.0), ("Michigan", 2024, 812.0), ("Oregon", 2024, 446.0)]
    notes = " ".join(eng.manifest(DS).notes)
    assert "IQVIA" in notes and "not stored" in notes and "agencymaterials" in notes
    assert not lake.exists() or not any(lake.rglob("*"))  # nothing written


def test_classes_are_never_added_to_make_all_classes(live: tuple[Registry, Engine, Path]) -> None:
    _, eng, _ = live
    out = eng.query_metric(
        DS,
        "outpatient_antibiotic_rx_rate_by_class",
        filters={"place": ["Michigan"]},
        group_by=["antibiotic_class", "year"],
    )
    assert "sum(" not in out["sql"].lower()
    at = {c: i for i, c in enumerate(out["columns"])}
    assert sorted(
        (r[at["antibiotic_class"]], r[at["outpatient_antibiotic_rx_rate_by_class"]]) for r in out["rows"]
    ) == [
        ("Fluoroquinolones", 45.0),
        ("Penicillins", 190.0),
    ]


# --------------------------------------------------------------------- each contract rule, on the row it names


@pytest.mark.parametrize(
    ("bad", "rule", "status"),
    [
        (_row("All classes", 2023, "Michigan", 700.0), "one_row_per_class_year_place_age_and_sex", "warn"),
        (_row("Tetracycline", 2024, "Michigan", 30.0), "state_rows_only_four_classes_and_all", "fail"),
        (_row("Macrolides", 2024, "Oregon", 500.0), "state_four_classes_within_all_classes", "warn"),
        (_row("Penicillins", 2024, "Oregon", -1.0), "rate_not_negative", "fail"),
        (_row("Penicillins", 2024, "Oregon", None), "state_rates_present", "warn"),
        (_row("Carbapenems", 2024, "National", 1.0), "class_is_one_cdc_publishes", "warn"),
    ],
)
def test_each_rule_catches_the_row_it_names(bad: dict[str, str], rule: str, status: str) -> None:
    assert _statuses(ROWS)[rule] == "pass"
    assert _statuses([*ROWS, bad])[rule] == status


def test_national_classes_that_stop_adding_up_warn_but_rounding_passes() -> None:
    ok = [
        r if r["antibiotic_class"] != "Other" or r["age"] != ALL[0] else _row("Other", 2024, "National", 14.0)
        for r in ROWS
    ]
    assert _statuses(ok)["national_classes_add_up_to_all_classes"] == "pass"  # 4 off: rounding
    off = [
        r if r["antibiotic_class"] != "Other" or r["age"] != ALL[0] else _row("Other", 2024, "National", 30.0)
        for r in ROWS
    ]
    assert _statuses(off)["national_classes_add_up_to_all_classes"] == "warn"


def test_an_all_empty_rate_blocks_and_every_row_is_still_kept() -> None:
    rows = [{k: v for k, v in r.items() if k != "rate"} for r in ROWS]
    rows[0] = {**rows[0], "rate": ""}  # one row carries the field, empty, so the layout check sees it served
    con, got = _loaded(rows)
    status = {str(r["test"]): str(r["status"]) for r in got.quality.results}
    assert status["some_rates_present"] == "fail" and got.quality.blocking
    assert con.execute(f'SELECT COUNT(*) FROM "{DS}"').fetchone() == (len(ROWS),)
