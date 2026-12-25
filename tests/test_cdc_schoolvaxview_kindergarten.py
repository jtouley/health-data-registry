"""SchoolVaxView kindergarten coverage and exemptions (cdc_schoolvaxview_kindergarten): the real contract and
semantic model on hand-written rows.

Synthetic rows only, laid out like data.cdc.gov ijqb-a7ye. They pin hard rule 2 (percentages read as published,
never added up across vaccines, exemption types, states or years; the U.S. median never treated as a total) and
that a published code (NA, NReq, Nreq, NR) is no value, never zero, with the code kept beside it.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from health_data_registry import analysis, tools
from health_data_registry.query import Engine, compile_metric
from health_data_registry.registry import Registry, load_registry
from health_data_registry.store import build_snapshot, write_ndjson
from tests.conftest import raw_fetch
from tests.fixture_lake_helpers import built as fixture_built

ROOT = Path(__file__).resolve().parents[1]
DS = "cdc_schoolvaxview_kindergarten"


def row(
    place: str, year: str, vaccine: str, estimate: str, *, dose: str = "", **extra: str
) -> dict[str, Any]:
    kind = "National" if place in ("United States", "U.S. Median") else "States"
    return {"vaccine": vaccine, "dose": dose, "geography_type": kind, "geography": place, "year_season": year,
            "coverage_estimate": estimate, "survey_type": "Census", **extra}  # fmt: skip


ROWS = [
    row("Michigan", "2023-24", "MMR", "92.1", population_sample_size="110000", percent_surveyed="100"),
    row("Michigan", "2024-25", "MMR", "91.6"),
    row("Ohio", "2024-25", "MMR", "89.0"),
    row("U.S. Median", "2024-25", "MMR", "92.5"),
    row("Michigan", "2024-25", "Hepatitis B", "NReq", foot_notes="†"),
    row("Michigan", "2022-23", "MMR", "NR"),
    row("Ohio", "2023-24", "Polio", "NA"),
    row("Ohio", "2023-24", "Hepatitis B", "Nreq"),
    row("Ohio", "2022-23", "Hepatitis B", " NReq "),
    row("Michigan", "2024-25", "Exemption", "6.8", dose="Any Exemption", number_of_exemptions="7500"),
    row("Michigan", "2024-25", "Exemption", "6.5", dose="Non-Medical Exemption", number_of_exemptions="7200"),
    row("Michigan", "2024-25", "Exemption", "0.1", dose="Medical Exemption", foot_notes="<"),
    row("Michigan", "2024-25", "Varicella", "90.2", dose="2 Doses (or disease history)"),
    row("Michigan", "2024-25", "Varicella", "93.0", dose="1 Dose (or disease history)"),
]


@pytest.fixture
def built(tmp_path: Path) -> tuple[Registry, Engine]:
    reg = load_registry(ROOT)
    lake = tmp_path / "lake"
    lake.mkdir()
    f = tmp_path / "rows.ndjson"
    write_ndjson(f, ROWS)
    build_snapshot(lake, reg.get(DS), [raw_fetch("https://data.cdc.gov/resource/ijqb-a7ye.json", ROWS)], [f])
    return reg, Engine(registry=reg, lake=lake, hub=None, fetch_at_run_time=False)


def _rows(out: Any) -> list[dict[str, Any]]:
    return [dict(zip(out["columns"], r, strict=True)) for r in out["rows"]]


def test_no_metric_sums_a_percent() -> None:
    ds = load_registry(ROOT).get(DS)
    for name in ("kindergarten_coverage", "exemption_percent", "exemptions_reported"):
        assert ds.semantic.metric(name).aggregation == "none"
        cm = compile_metric(ds, name, group_by=["place", "school_year"])
        assert "sum(" not in cm.sql.lower() and "not summed" in cm.method


def test_codes_are_no_value_and_kept_as_published(built: tuple[Registry, Engine]) -> None:
    _reg, eng = built
    out = tools.query_sql(
        eng,
        f"SELECT year_season, vaccine, coverage_estimate, estimate_as_published FROM {DS} "
        "WHERE coverage_estimate IS NULL ORDER BY geography, year_season, vaccine",
        fmt="json",
    )
    got = [
        (r["year_season"], r["vaccine"], r["coverage_estimate"], r["estimate_as_published"])
        for r in _rows(out)
    ]
    # Every declared code, the one that differs only in case (Nreq) and a padded one: no value, code kept as sent.
    assert got == [
        ("2022-23", "MMR", None, "NR"),
        ("2024-25", "Hepatitis B", None, "NReq"),
        ("2022-23", "Hepatitis B", None, " NReq "),
        ("2023-24", "Hepatitis B", None, "Nreq"),
        ("2023-24", "Polio", None, "NA"),
    ]


@pytest.mark.parametrize("code", ["N/A", "nr", "95.0*"])
def test_an_undeclared_code_is_left_empty_and_flagged(tmp_path: Path, code: str) -> None:
    """A code the contract doesn't declare is never guessed at: the cell is empty, flagged, the text kept."""
    reg = load_registry(ROOT)
    lake = tmp_path / "lake"
    lake.mkdir()
    rows = [*ROWS, row("Ohio", "2024-25", "Polio", code)]
    f = tmp_path / "rows.ndjson"
    write_ndjson(f, rows)
    m = build_snapshot(
        lake, reg.get(DS), [raw_fetch("https://data.cdc.gov/resource/ijqb-a7ye.json", rows)], [f]
    )
    assert any(reason.endswith("isn't a number") and n == 1 for _c, reason, n in m.silver["problems"])


def test_get_series_reads_coverage_and_exemptions_apart(built: tuple[Registry, Engine]) -> None:
    reg, eng = built
    mmr = _rows(tools.get_series(reg, eng, condition="MMR", locations=["Michigan"], fmt="json"))
    assert {(r["year"], r["value"]) for r in mmr} == {("2022-23", None), ("2023-24", 92.1), ("2024-25", 91.6)}
    ex = _rows(tools.get_series(reg, eng, condition="Exemption", locations=["Michigan"], fmt="json"))
    # Any, medical and non-medical exemptions come back as their own rows.
    assert {(r["condition"], r["value"]) for r in ex} == {
        ("Kindergartners with any exemption", 6.8),
        ("Kindergartners with a medical exemption", 0.1),
        ("Kindergartners with a non-medical exemption", 6.5),
    }
    var = _rows(
        tools.get_series(
            reg, eng, condition="Varicella vaccination coverage", locations=["Michigan"], fmt="json"
        )
    )
    assert [r["value"] for r in var] == [90.2]  # two doses only, never added to one dose


def test_get_series_shows_the_code_cdc_printed(tmp_path: Path) -> None:
    """A printed code is shown as printed, never called an empty cell; its meaning is in the source's notes here
    (CDC defines NReq, not NR), so the row points to them and denies none. A cell that was empty still says so."""
    reg = load_registry(ROOT)
    lake = tmp_path / "lake"
    lake.mkdir()
    rows = [*ROWS, row("Michigan", "2021-22", "MMR", ""), row("Michigan", "2020-21", "MMR", "NReq")]
    f = tmp_path / "rows.ndjson"
    write_ndjson(f, rows)
    build_snapshot(lake, reg.get(DS), [raw_fetch("https://data.cdc.gov/resource/ijqb-a7ye.json", rows)], [f])
    eng = Engine(registry=reg, lake=lake, hub=None, fetch_at_run_time=False)
    answer = tools.get_series(reg, eng, condition="MMR", locations=["Michigan"], fmt="json")
    out = _rows(answer)
    said = {r["year"]: (r["value"], r["period_status"]) for r in out}
    assert said["2022-23"] == (
        None,
        'not published as a number: the publisher printed "NR"; this source\'s notes say what its codes mean, where the publisher does',
    )
    assert said["2021-22"] == (
        None,
        "suppressed or not published: the publisher's cell for this row is empty",
    )
    assert 'the publisher printed "NReq"; this source\'s notes say' in said["2020-21"][1]
    assert isinstance(answer, dict) and any("NReq" in n and "not required" in n for n in answer["notes"])
    assert said["2023-24"][0] == 92.1 and "printed" not in said["2023-24"][1]


def test_states_and_the_median_are_never_added(built: tuple[Registry, Engine]) -> None:
    """Each state's and the median's percentage comes back on its own row as published, never added (ADR 0018:
    no longer refused)."""
    _reg, eng = built
    out = eng.query_metric(DS, "kindergarten_coverage", filters={"school_year": "2024-25", "vaccine": "MMR"})
    assert len(out["rows"]) > 1 and "sum(" not in out["sql"].lower()
    assert "never added up or averaged" in out["method"]


def test_a_coverage_question_is_routed_here(built: tuple[Registry, Engine]) -> None:
    reg, eng = built
    for question in (
        "kindergarten MMR vaccination coverage in Michigan",
        "vaccine exemptions among kindergartners",
    ):
        out = tools.suggest_datasets(reg, question, engine=eng, fmt="json")
        rows = _rows(out)
        # No source declares its places yet (#111), so the best a question gets is "unknown" for the place alone:
        # it is offered first, with that one open question.
        assert rows[0]["source_id"] == DS and rows[0]["can_answer"] == "unknown", question
        assert rows[0]["why"].startswith("this source doesn't declare which places it covers yet"), question
        assert ";" not in rows[0]["why"], question


@pytest.mark.parametrize(
    ("extra", "failed"),
    [
        (row("Ohio", "2024-25", "MMR", "88.0"), "grain_unique"),
        (
            {k: v for k, v in row("Ohio", "2022-23", "MMR", "88.0").items() if k != "dose"},
            "dose_empty_is_text",
        ),
    ],
)
def test_a_repeated_row_or_a_missing_dose_is_reported_and_keeps_every_row(
    tmp_path: Path, extra: dict[str, Any], failed: str
) -> None:
    """One row per vaccine, dose, place and school year, and an empty dose always as empty text: each is watched,
    and nothing is changed or dropped when it stops holding."""
    engine, manifest = fixture_built(tmp_path, DS, [*ROWS, extra])
    assert manifest.row_count == len(ROWS) + 1
    assert manifest.quality is not None
    assert [r["test"] for r in manifest.quality["results"] if r["status"] != "pass"] == [failed]


@pytest.mark.parametrize("asked", ["Medical exemption", "kindergartners with a medical exemption"])
def test_a_medical_exemption_question_gets_the_medical_figure_under_its_own_label(
    built: tuple[Registry, Engine], asked: str
) -> None:
    """Never the non-medical figure in its place. The words are also part of "non-medical exemption", so that row
    may come too, under its own label."""
    reg, eng = built
    out = _rows(tools.get_series(reg, eng, condition=asked, locations=["Michigan"], fmt="json"))
    got = {r["condition"]: r["value"] for r in out}
    assert got["Kindergartners with a medical exemption"] == 0.1
    assert got.get("Kindergartners with a non-medical exemption", 6.5) == 6.5
    assert "Kindergartners with any exemption" not in got


def test_exemption_is_never_offered_as_vaccination_coverage() -> None:
    """The coverage metric filters exemption rows out, so its template leaves the label out (except_labels)."""
    reg = load_registry(ROOT)
    assert reg.get(DS).condition_series("Exemption") == []
    for question in ("exemption", "kindergarten exemption"):
        assert "Kindergarten Exemption vaccination coverage" not in " ".join(tools.gated_hints(reg, question))
        served = {s.label for d, s in tools.series_for(reg, question) if d.id == DS}
        assert served == {
            "Kindergartners with any exemption",
            "Kindergartners with a medical exemption",
            "Kindergartners with a non-medical exemption",
        }, question


def test_a_declined_exemption_coverage_question_names_the_exemption_series_first() -> None:
    reg = load_registry(ROOT)
    out = tools.unknown_condition(reg, "Kindergarten Exemption vaccination coverage", "json")
    assert isinstance(out, dict)
    assert out["nearest_served"][0] == (
        f"Kindergartners with any exemption ({DS}) and Kindergartners with a medical exemption ({DS}) and "
        f"Kindergartners with a non-medical exemption ({DS}): "
        "ask for 'Exemption'"
    )


def test_cdcs_less_than_mark_is_on_the_row_it_qualifies(tmp_path: Path) -> None:
    """CDC's '<' means fewer than 0.1% had the exemption, so the 0.1 printed is an upper limit: the mark is in the
    row's flag, in a series and in a comparison, and its meaning goes with the answer."""
    low, plain = (
        row(place, "2023-24", "Exemption", value) | {"dose": "Medical Exemption", "foot_notes": notes}
        for place, value, notes in (("Louisiana", "0.1", "<. †"), ("Ohio", "0.3", "†"))
    )
    engine, _ = fixture_built(tmp_path, DS, [*ROWS, low, plain])
    asked = "Kindergartners with a medical exemption"
    out = tools.get_series(
        engine.registry, engine, condition=asked, locations=["Louisiana", "Ohio"], fmt="json"
    )
    assert {r["location"]: r["flag"] for r in _rows(out)} == {"Louisiana": "<. †", "Ohio": "†"}
    compared = str(
        analysis.compare_rates(
            engine.registry, engine, condition=asked, location="Louisiana", year=2023, other_location="Ohio"
        )
    )
    assert "publisher flag: <. †" in compared and "an upper limit, not an estimate" in compared
