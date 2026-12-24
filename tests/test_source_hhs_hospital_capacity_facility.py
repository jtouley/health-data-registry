"""hhs_hospital_capacity_facility (HHS's COVID-19 hospital data by facility, read from Carnegie Mellon University's
copy) through the real catalog.

Synthetic records only (hard rule 5): the hospitals and values are made up; the field names, the two spellings of the
suppression code and the dates' format are the copy's.
"""

from __future__ import annotations

import csv
import functools
import io
import json
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
import yaml

from health_data_registry import publish, tools, transform_gen
from health_data_registry.adapters import https_csv
from health_data_registry.query import Engine
from health_data_registry.registry import CatalogEntry, Registry, load_registry
from health_data_registry.store import build_snapshot, write_ndjson
from tests.conftest import raw_fetch, without_whole_load
from tests.quality_helpers import failed_checks

ROOT = Path(__file__).resolve().parents[1]
DS = "hhs_hospital_capacity_facility"
URL = "https://api.delphi.cmu.edu/epidata/covid_hosp_facility/"
FIXTURE = ROOT / f"tests/fixtures/transform/raw_records/{DS}/20260108T000000Z-000000000940.ndjson"
PUBLISHED = [json.loads(line) for line in FIXTURE.read_text(encoding="utf-8").splitlines()]
# The rows that pass every rule: all but the week with admissions beside a zero, which one rule warns about.
RECORDS = [r for r in PUBLISHED if r["collection_week"] != "20230618"]
GENERAL = "EXAMPLE GENERAL HOSPITAL"
PATIENTS = "COVID-19 patients in hospital"


@functools.cache
def _registry() -> Registry:
    return without_whole_load(load_registry(ROOT), DS)


def _build(
    tmp_path: Path, records: list[dict[str, str]], registry: Registry | None = None
) -> tuple[Registry, Engine, Path, Any]:
    reg, lake, parsed = registry or _registry(), tmp_path / "lake", tmp_path / "hospitals.ndjson"
    lake.mkdir(parents=True)
    write_ndjson(parsed, records)
    manifest = build_snapshot(lake, reg.get(DS), [raw_fetch(URL, records)], [parsed])
    return reg, Engine(registry=reg, lake=lake), lake, manifest


@pytest.fixture
def loaded_hospitals(tmp_path: Path) -> tuple[Registry, Engine, Path, Any]:
    return _build(tmp_path, PUBLISHED)


def _series(loaded: tuple[Registry, Engine, Path, Any], condition: str, *places: str) -> dict[str, Any]:
    reg, eng, _, _ = loaded
    out = tools.get_series(reg, eng, condition=condition, locations=list(places), fmt="json")
    assert isinstance(out, dict), out
    return out


def _cells(out: dict[str, Any], *names: str) -> list[tuple[str, ...]]:
    at = {c: i for i, c in enumerate(out["columns"])}
    return [tuple(str(r[at[n]]) for n in names) for r in out["rows"]]


def test_one_hospitals_patients_are_read_as_published_with_the_suppressed_week_marked(
    loaded_hospitals: tuple[Registry, Engine, Path, Any],
) -> None:
    """A figure under four is HHS's code beside an empty value, a blank stays blank, and a printed 0 stays 0."""
    out = _series(loaded_hospitals, PATIENTS, "Example General Hospital")
    assert _cells(out, "location", "year", "value", "flag") == [
        (GENERAL, "2021-01-03", "19.4", "None"),
        (GENERAL, "2021-01-10", "None", "-999999.0"),
        (GENERAL, "2021-01-17", "None", "None"),
        (GENERAL, "2023-06-18", "0.0", "None"),
    ]
    assert any("'-999999.0' = suppressed by HHS" in n for n in out["notes"])


def test_admissions_are_a_weekly_total_and_never_the_patients_figure(
    loaded_hospitals: tuple[Registry, Engine, Path, Any],
) -> None:
    out = _series(loaded_hospitals, "COVID-19 hospital admissions", GENERAL)
    assert _cells(out, "year", "value", "flag", "measure")[:2] == [
        ("2021-01-03", "20.0", "None", "hospitalized"),
        ("2021-01-10", "None", "-999999", "hospitalized"),
    ]
    units = {m.name: m.unit for m in _registry().get(DS).semantic.measures}
    assert units["adult_covid_admissions"] == "admissions (total for the week)"
    assert units["adult_covid_patients_avg"] == "patients (average per day)"


def test_every_answer_says_whose_figures_they_are_and_whose_copy_was_read(
    loaded_hospitals: tuple[Registry, Engine, Path, Any],
) -> None:
    reg, eng, _, _ = loaded_hospitals
    sql = tools.query_sql(eng, f"SELECT hospital_name, week_start FROM {DS}")
    provenance = tools.get_provenance(reg, eng, source_id=DS)
    for said in (
        "\n".join(_series(loaded_hospitals, PATIENTS, GENERAL)["notes"]),
        sql if isinstance(sql, str) else str(sql),
        provenance if isinstance(provenance, str) else provenance.render("csv"),
    ):
        assert "they are HHS's" in said
        assert "Carnegie Mellon University's Delphi group's copy" in said
        assert "COVID-19 Reported Patient Impact and Hospital Capacity by Facility" in said
    assert "Carnegie Mellon University's copy" in tools.source_name(reg.get(DS))


def test_only_this_source_is_read_from_a_copy() -> None:
    """ADR 0002's exception is for one source; another copy needs its own decision."""
    assert [ds.id for ds in _registry() if ds.entry.copy_of is not None] == [DS]


@pytest.mark.parametrize(
    ("field", "value"),
    [("url", "https://api.delphi.cmu.edu/x"), ("url", "http://healthdata.gov/x"), ("why", " ")],
)
def test_the_copy_block_is_refused_when_it_is_wrong(field: str, value: str) -> None:
    raw = yaml.safe_load((ROOT / f"catalog/{DS}.yaml").read_text(encoding="utf-8"))
    raw["copy_of"][field] = value
    with pytest.raises(ValueError, match="copy_of"):
        CatalogEntry.model_validate(raw)


def test_a_part_of_a_name_is_offered_and_never_served(
    loaded_hospitals: tuple[Registry, Engine, Path, Any],
) -> None:
    out = _series(loaded_hospitals, PATIENTS, "Example General")
    assert out["refused"] == "filter_matched_nothing" and not out.get("rows")
    assert out["nearest_served"] == [f"{GENERAL}: ask for this hospital by its full name ({DS})"]


def test_a_part_of_a_name_beside_a_hospital_found_is_named_in_the_answer(
    loaded_hospitals: tuple[Registry, Engine, Path, Any],
) -> None:
    other = next(r["hospital_name"] for r in RECORDS if r["hospital_name"] != GENERAL)
    out = _series(loaded_hospitals, PATIENTS, other, "Example General")
    assert {name for (name,) in _cells(out, "location")} == {other}
    said = f"{DS} has no rows for: Example General. It has {GENERAL}: ask for this hospital by its full name ({DS})."
    assert said in out["notes"]


def test_a_city_gets_its_hospitals_by_name_and_no_city_figure(
    loaded_hospitals: tuple[Registry, Engine, Path, Any],
) -> None:
    out = _series(loaded_hospitals, PATIENTS, "Exampleville")
    assert out["refused"] == "filter_matched_nothing" and not out.get("rows")
    assert len(out["nearest_served"]) == 3
    assert all("a hospital in Exampleville, not Exampleville as a whole" in n for n in out["nearest_served"])


def _suggested(question: str) -> dict[str, str]:
    out = tools.suggest_datasets(_registry(), question)
    text = out if isinstance(out, str) else out.render("csv")
    rows = csv.DictReader(line for line in io.StringIO(text) if not line.startswith("#"))
    return next(r for r in rows if r["source_id"] == DS)


def test_a_question_naming_a_hospital_is_routed_here() -> None:
    row = _suggested("How many COVID-19 patients were in Sinai-Grace Hospital in Detroit in January 2021?")
    assert row["can_answer"] == "unknown" and "it may hold a site you name" in row["why"], row


def test_a_plain_case_question_is_never_answered_with_hospital_patients() -> None:
    assert _suggested("COVID-19 cases in Michigan in 2021")["can_answer"] == "no"
    assert all(ds.id != DS for ds, _ in tools.series_for(_registry(), "COVID-19"))


def _fired(manifest: Any) -> list[str]:
    """The checks that found something; a check of codes in a column with none has nothing to evaluate."""
    return [r["test"] for r in manifest.quality["results"] if r["status"] not in ("pass", "not_evaluated")]


def test_a_zero_beside_admissions_is_kept_and_warned_about(
    loaded_hospitals: tuple[Registry, Engine, Path, Any],
) -> None:
    *_, manifest = loaded_hospitals
    assert _fired(manifest) == ["zero_patients_beside_admissions"]
    assert manifest.quality["rule_errors"] == []


@pytest.mark.parametrize(
    ("change", "rule"),
    [
        ({"collection_week": "20210101"}, "week_starts_on_a_sunday"),
        ({"total_adult_patients_hospitalized_confirmed_covid_7_day_avg": "2.1"}, "adult_covid_patients_avg_in_range"),
        ({"total_adult_patients_hospitalized_confirmed_covid_7_day_avg": "hidden"}, "adult_covid_patients_avg_codes_known"),
        ({"total_adult_patients_hospitalized_confirmed_covid_7_day_coverage": "8"}, "adult_covid_patients_days_reported_0_to_7"),
        ({"hospital_name": GENERAL}, "one_name_per_hospital"),
    ],
)  # fmt: skip
def test_each_rule_fires_on_the_row_it_is_for(tmp_path: Path, change: dict[str, str], rule: str) -> None:
    *_, manifest = _build(tmp_path, [*RECORDS[:-1], {**RECORDS[-1], **change}])
    assert _fired(manifest) == [rule]


def test_two_releases_in_one_copy_fail_a_check(tmp_path: Path) -> None:
    """Their weeks start on different days and overlap; the load is served with the failed check on its answers."""
    *_, m = _build(tmp_path, [*RECORDS[:-1], {**RECORDS[-1], "publication_date": "20230623"}])
    assert any("one_release" in test for test in failed_checks(m))


def test_the_request_is_one_release_of_michigan_hospitals_and_the_adapter_reads_its_csv() -> None:
    ds = _registry().get(DS)
    assert "publication_dates=20240308" in ds.entry.source.api_url
    assert "230024" in ds.entry.source.api_url  # Sinai-Grace
    header = ",".join(RECORDS[0])
    body = "\n".join([header, *(",".join(r.values()) for r in RECORDS)]).encode()
    assert https_csv.records(ds.entry, body) == RECORDS


def test_a_state_asked_is_never_offered_the_hospitals_that_have_its_name(tmp_path: Path) -> None:
    named = {**PUBLISHED[0], "hospital_pk": "999999", "hospital_name": "EXAMPLE HOSPITAL OF MICHIGAN"}
    loaded = _build(tmp_path, [*PUBLISHED, named])
    out = _series(loaded, PATIENTS, "Michigan")
    assert out["refused"] == "filter_matched_nothing"
    assert not any("by its full name" in n for n in out.get("nearest_served", []))


def test_the_gbd_aligned_answer_names_the_hospital_a_part_of_a_name_may_mean(
    loaded_hospitals: tuple[Registry, Engine, Path, Any],
) -> None:
    reg, eng, _, _ = loaded_hospitals
    out = tools.get_aligned_with_gbd(reg, eng, condition=PATIENTS, locations=[GENERAL, "Example General"],
                                     fmt="json")  # fmt: skip
    assert f"{GENERAL}: ask for this hospital by its full name" in str(out)


def _sized_to(records: list[dict[str, str]]) -> Registry:
    """The real whole-load rules with the finished release's figures replaced by these synthetic rows' own."""

    def total(field: str) -> int:
        return sum(
            int(float(r[field])) for r in records if r.get(field) and not r[field].startswith("-999999")
        )

    counts = {
        "archived_row_count": (len(records), len(records)),
        "archived_hospital_count": len({r["hospital_pk"] for r in records}),
        "archived_week_count": len({r["collection_week"] for r in records}),
    }
    reg = load_registry(ROOT)
    ds = reg.get(DS)
    quality = []
    for rule in ds.contract.quality:
        if rule.id in counts:
            rule = replace(rule, bound=counts[rule.id])
        elif rule.id == "archived_admission_totals":
            covid = total("previous_day_admission_adult_covid_confirmed_7_day_sum")
            flu = total("previous_day_admission_influenza_confirmed_7_day_sum")
            assert rule.query is not None
            rule = replace(rule, query=rule.query.replace("191407", str(covid)).replace("12118", str(flu)))
        quality.append(rule)
    held = replace(ds, contract=replace(ds.contract, quality=tuple(quality)))
    return replace(reg, datasets={**reg.datasets, DS: held})


def test_a_partial_or_altered_copy_fails_its_archive_check(tmp_path: Path) -> None:
    reg = _sized_to(PUBLISHED)
    *_, whole = _build(tmp_path / "whole", PUBLISHED, reg)
    assert not [r for r in _fired(whole) if r.startswith("archived_")]
    *_, part = _build(tmp_path / "part", PUBLISHED[:-1], reg)
    assert any("archived_row_count" in test for test in failed_checks(part))
    field = "previous_day_admission_adult_covid_confirmed_7_day_sum"
    first = next(i for i, r in enumerate(PUBLISHED) if r.get(field) and not r[field].startswith("-999999"))
    altered = [*PUBLISHED]
    altered[first] = {**PUBLISHED[first], field: str(int(float(PUBLISHED[first][field])) + 1)}
    *_, other = _build(tmp_path / "altered", altered, reg)
    assert any("archived_admission_totals" in test for test in failed_checks(other))


def test_the_public_cards_say_the_figures_are_read_from_a_copy(
    loaded_hospitals: tuple[Registry, Engine, Path, Any],
) -> None:
    """Someone who downloads the files gets no server note, so the card carries it (ADR 0002's exception)."""
    reg, _, _, manifest = loaded_hospitals
    ds = reg.get(DS)
    hosted = publish.hosted_card(
        ds, manifest, release="r1", run_date="2026-01-08", rows=6, sha="0" * 64, repo=None
    )
    listed = publish.listed_card(ds, release="r1", run_date="2026-01-08")
    for card in (hosted, listed):
        assert "read from Carnegie Mellon University's Delphi group's copy" in card
        assert "have not been checked against HHS's own file" in card
    assert "Hosted copy of the publisher's table," not in hosted


def test_a_whole_load_rule_only_warns_on_the_synthetic_fixtures() -> None:
    """A real build takes it as the error the contract says; `make transform`'s few made-up rows are never a whole
    load, so there it warns (and still runs)."""
    ds = load_registry(ROOT).get(DS)
    severity = {
        t["odcs_check"]["name"]: t["odcs_check"]["config"]["severity"]
        for t in transform_gen.quality_tests(ds)
    }
    assert (
        severity[f"{DS}_archived_row_count"] == "{{ 'warn' if var('live_only_models', false) else 'error' }}"
    )
    assert severity[f"{DS}_one_release"] == "error"
