"""cdc_nors_outbreaks (CDC's National Outbreak Reporting System, data.cdc.gov 5xkq-dg7x) through the real catalog.

Synthetic records only (hard rule 5): the values below are made up; the field names, labels and the way Socrata
leaves an empty field out of a row are the publisher's.
"""

from __future__ import annotations

import csv
import functools
import io
import json
from pathlib import Path
from typing import Any

import pytest

from health_data_registry import tools
from health_data_registry.query import Engine
from health_data_registry.registry import Registry, load_registry
from health_data_registry.store import build_snapshot, write_ndjson
from tests.conftest import raw_fetch

ROOT = Path(__file__).resolve().parents[1]
DS = "cdc_nors_outbreaks"
URL = "https://data.cdc.gov/resource/5xkq-dg7x.json"


def rec(year: str, state: str, mode: str, illnesses: str, **fields: str) -> dict[str, str]:
    """One Socrata row: only the fields CDC published (an empty one is left out of the row)."""
    return {
        "year": year,
        "month": fields.pop("month", "6"),
        "state": state,
        "primary_mode": mode,
        "illnesses": illnesses,
        **fields,
    }


NORO = {"etiology": "Norovirus Genogroup II", "etiology_status": "Confirmed"}
RECORDS = [
    rec(
        "2023",
        "Michigan",
        "Person-to-person",
        "40",
        **NORO,
        setting="Long-term care/nursing home/assisted living facility",
        hospitalizations="2",
        info_on_hospitalizations="30",
        deaths="1",
        info_on_deaths="30",
    ),
    # Two genotypes of one virus: still a norovirus outbreak.
    rec(
        "2023",
        "Michigan",
        "Food",
        "25",
        etiology="Norovirus Genogroup II;Norovirus Genogroup II",
        etiology_status="Confirmed;Confirmed",
        serotype_or_genotype="GII.4 Sydney;GII.6",
        hospitalizations="0",
        info_on_hospitalizations="20",
        food_vehicle="salad, unspecified",
        ifsac_category="Multiple",
    ),
    rec(
        "2022",
        "Michigan",
        "Person-to-person",
        "10",
        **NORO,
        month="2",
        hospitalizations="0",
        info_on_hospitalizations="10",
    ),
    rec(
        "2023",
        "Ohio",
        "Food",
        "12",
        etiology="Salmonella enterica",
        etiology_status="Confirmed",
        serotype_or_genotype="Enteritidis",
        hospitalizations="3",
        info_on_hospitalizations="12",
        food_vehicle="chicken",
        food_contaminated_ingredient="chicken",
        ifsac_category="Chicken",
    ),
    # Two Salmonella etiologies, both serotype Enteritidis: in the Salmonella and the Enteritidis series alike.
    rec(
        "2023",
        "Ohio",
        "Food",
        "7",
        etiology="Salmonella enterica;Salmonella enterica",
        etiology_status="Confirmed;Confirmed",
        serotype_or_genotype="Enteritidis;Enteritidis",
    ),
    rec(
        "2023",
        "Ohio",
        "Water",
        "9",
        etiology="Cryptosporidium parvum",
        etiology_status="Confirmed",
        water_exposure="Recreational water -- treated",
        water_type="Pool - Other Swimming Pool",
    ),
    # Two different pathogens: kept, and in neither pathogen's series.
    rec(
        "2023",
        "Michigan",
        "Food",
        "18",
        etiology="Norovirus Genogroup II;Clostridium perfringens",
        etiology_status="Suspected;Confirmed",
    ),
    rec(
        "2022",
        "Multistate",
        "Animal contact",
        "4",
        etiology="Salmonella enterica",
        etiology_status="Confirmed",
        serotype_or_genotype="Typhimurium",
        animal_type="Poultry",
    ),
    rec("2023", "Ohio", "Indeterminate/unknown", "6"),
]


@functools.cache
def _registry() -> Registry:
    """The real catalog, loaded once for this module: loading it is the slow part of every test here."""
    return load_registry(ROOT)


def _build(tmp_path: Path, records: list[dict[str, str]]) -> tuple[Registry, Engine, Path, Any]:
    reg = _registry()
    lake = tmp_path / "lake"
    lake.mkdir()
    f = tmp_path / "p.ndjson"
    write_ndjson(f, records)
    m = build_snapshot(lake, reg.get(DS), [raw_fetch(URL, records)], [f])
    return reg, Engine(registry=reg, lake=lake), lake, m


@pytest.fixture
def real(tmp_path: Path) -> tuple[Registry, Engine, Path, Any]:
    return _build(tmp_path, RECORDS)


def _rows(out: Any) -> list[dict[str, str]]:
    text = out if isinstance(out, str) else out.render("csv")
    return list(csv.DictReader(line for line in io.StringIO(text) if not line.startswith("#")))


def _series(eng: Engine, condition: str, places: list[str]) -> list[tuple[str, str, Any, str]]:
    out = tools.get_series(_registry(), eng, condition=condition, locations=places, source_id=DS, fmt="json")
    assert isinstance(out, dict), out
    at = {c: i for i, c in enumerate(out["columns"])}
    return sorted(
        (r[at["location"]], str(r[at["year"]]), r[at["value"]], r[at["condition"]]) for r in out["rows"]
    )


def test_a_norovirus_outbreak_question_routes_here() -> None:
    rows = _rows(tools.suggest_datasets(_registry(), "norovirus outbreaks in Michigan"))
    row = next(r for r in rows if r["source_id"] == DS)
    # It fits on condition and measure; whether it covers Michigan stays unknown until its places are declared
    # (#223), so it is never a "no".
    assert row["can_answer"] == "unknown", row
    assert row["why"].startswith("this source doesn't declare which places it covers yet"), row


def test_a_plain_disease_question_never_gets_outbreak_illnesses() -> None:
    """Outbreak illnesses are not all cases of a disease: only a question about outbreaks reaches them."""
    reg = _registry()
    for asked in ("legionellosis", "Legionella", "norovirus", "Salmonella", "STEC"):
        assert [s for ds, s in tools.series_for(reg, asked) if ds.id == DS] == [], asked
    for asked in ("legionellosis outbreaks", "Legionella outbreak", "norovirus outbreaks"):
        assert [s for ds, s in tools.series_for(reg, asked) if ds.id == DS], asked


def test_norovirus_illnesses_add_up_over_outbreaks_by_state_and_year(
    real: tuple[Registry, Engine, Path, Any],
) -> None:
    _, eng, _, _ = real
    got = [(p, y, v) for p, y, v, _ in _series(eng, "norovirus outbreaks", ["Michigan"])]
    # 2023: 40 + 25 (two genotypes of one virus); the norovirus-and-C. perfringens outbreak is in neither series.
    assert got == [("Michigan", "2022", 10), ("Michigan", "2023", 65)]


def test_an_outbreak_with_two_pathogens_is_kept_but_in_no_pathogen_series(
    real: tuple[Registry, Engine, Path, Any],
) -> None:
    _, eng, _, _ = real
    # The series exists and is reached by the question, so an empty answer below is the series reading no row,
    # not a refusal for an unknown condition.
    assert [s for ds, s in tools.series_for(_registry(), "Clostridium perfringens outbreaks") if ds.id == DS]
    out = tools.get_series(
        _registry(),
        eng,
        condition="Clostridium perfringens outbreaks",
        locations=["Michigan"],
        source_id=DS,
        fmt="json",
    )
    # Michigan's only C. perfringens outbreak also had norovirus: no C. perfringens row comes back for it.
    assert isinstance(out, dict), out
    assert out.get("refused") == "filter_matched_nothing", out
    out = tools.query_sql(eng, f"SELECT count(*) AS n, sum(illnesses) AS ill FROM {DS}", fmt="json")
    assert isinstance(out, dict), out
    # Every outbreak has its illness count, so none is counted as having no number (ADR 0018's column beside it).
    assert out["rows"] == [[len(RECORDS), sum(int(r["illnesses"]) for r in RECORDS), 0]]


def test_a_serotype_series_answers_only_when_the_serotype_is_asked(
    real: tuple[Registry, Engine, Path, Any],
) -> None:
    _, eng, _, _ = real
    plain = _series(eng, "Salmonella outbreaks", ["Ohio"])
    # 12 + 7: the outbreak listing Salmonella twice is one Salmonella outbreak.
    assert [(p, y, v) for p, y, v, _ in plain] == [("Ohio", "2023", 19)]
    assert all("Enteritidis" not in c for *_, c in plain)
    sero = _series(eng, "Salmonella Enteritidis outbreaks", ["Ohio"])
    # The serotype series reads the same outbreaks its parent does: 'Enteritidis;Enteritidis' is Enteritidis.
    assert [(p, y, v) for p, y, v, _ in sero] == [("Ohio", "2023", 19)]
    assert all("Enteritidis" in c for *_, c in sero)


def test_stec_synonyms_name_the_series() -> None:
    reg = _registry()
    for asked in ("STEC outbreaks", "Shiga toxin-producing E. coli outbreaks", "E. coli outbreaks"):
        found = [s.condition for ds, s in tools.series_for(reg, asked) if ds.id == DS]
        assert found == ["STEC outbreaks"], asked
    found = [s.condition for ds, s in tools.series_for(reg, "E. coli O157 outbreaks") if ds.id == DS]
    assert found == ["STEC O157:H7 outbreaks"]


def test_an_unreported_death_count_is_empty_not_zero(real: tuple[Registry, Engine, Path, Any]) -> None:
    _, eng, _, _ = real
    out = tools.query_sql(
        eng,
        f"SELECT deaths, info_on_deaths FROM {DS} WHERE state = 'Ohio' AND primary_mode = 'Water'",
        fmt="json",
    )
    assert isinstance(out, dict), out
    assert out["rows"] == [[None, None]]


def test_raw_layer_keeps_the_publisher_values_as_sent(real: tuple[Registry, Engine, Path, Any]) -> None:
    """Hard rule 15: the raw records dbt reads hold every value exactly as the publisher sent it (text)."""
    _, _, lake, _ = real
    files = list((lake / "raw_records" / DS).glob("*.ndjson"))
    assert len(files) == 1
    kept = [json.loads(line) for line in files[0].read_text(encoding="utf-8").splitlines()]
    for sent, row in zip(RECORDS, kept, strict=True):
        assert {k: row[k] for k in sent} == sent


def test_every_rule_passes_on_publisher_shaped_rows(real: tuple[Registry, Engine, Path, Any]) -> None:
    _, _, _, m = real
    assert {r["status"] for r in m.quality["results"]} == {"pass"}
    assert m.quality["rule_errors"] == []


def test_each_rule_fires_on_the_case_it_is_written_for(tmp_path: Path) -> None:
    """Every contract rule is shown catching its own bad case, not only passing on good data."""
    bad = [
        *RECORDS,
        rec("1965", "Ohio", "Water", "5"),
        rec("2023", "Ohio", "Food", "5", month="13"),
        rec("2023", "Ohio", "Airborne", "5"),
        rec("2023", "Ohio", "Food", "5", etiology="Norovirus", etiology_status="Probable"),
        rec("2023", "Ohio", "Food", "5", etiology="Norovirus;Sapovirus", etiology_status="Confirmed"),
        rec("2023", "Ohio", "Food", "1"),
        rec("2023", "Ohio", "Food", "9", hospitalizations="5", info_on_hospitalizations="4"),
        rec("2023", "Ohio", "Food", "9", deaths="5", info_on_deaths="4"),
        rec("2023", "Ohio", "Person-to-person", "5", food_vehicle="chicken"),
        rec("2023", "Ohio", "Food", "5", water_exposure="Drinking water"),
        rec("2023", "Ohio", "Food", "5", animal_type="Poultry"),
    ]
    _, _, _, m = _build(tmp_path, bad)
    status = {r["test"]: r["status"] for r in m.quality["results"]}
    for rule in (
        "year_from_1971",
        "month_is_1_to_12",
        "primary_mode_codes",
        "etiology_status_is_confirmed_or_suspected",
        "one_status_per_etiology",
        "illnesses_at_least_two",
        "hospitalized_among_those_with_information",
        "deaths_among_those_with_information",
        "food_fields_only_for_foodborne",
        "water_fields_only_for_waterborne",
        "animal_field_only_for_animal_contact",
    ):
        assert status[rule] == "warn", rule
