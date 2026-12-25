"""NNDSS's pediatric and varicella mortality labels count deaths, not cases (#471).

Both NNDSS sources print a few conditions whose counts are deaths (CDC's case definitions: an influenza-associated
pediatric death, a COVID-19-associated pediatric death, a varicella death). Their contracts declare them
(countsDeaths on the condition column), so their series are served under the deaths measure, as get_series, the
rate tools and suggest_datasets read it, and every other label stays a count of cases. On the real catalog,
contracts and semantic models (no rows are read).
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from health_data_registry import registry, tools
from health_data_registry.query import Engine
from health_data_registry.store import build_snapshot, write_ndjson
from tests.compare_publications_helpers import _annual
from tests.conftest import raw_fetch

ROOT = Path(__file__).resolve().parents[1]

DEATHS = [
    ("cdc_nndss_annual_tables", "Influenza-\u200bassociated pediatric mortality"),
    ("cdc_nndss_annual_tables", "Varicella mortality"),
    ("cdc_nndss_weekly", "COVID-19-associated pediatric mortality"),
    ("cdc_nndss_weekly", "Influenza-associated pediatric mortality"),
]


def _direct_sources(catalogue: registry.Registry, question: str) -> set[str]:
    out = tools.suggest_datasets(catalogue, question, fmt="json")
    assert isinstance(out, dict)
    role = out["columns"].index("role")
    return {r[0] for r in out["rows"] if r[role] == "direct"}


@pytest.mark.parametrize(("source_id", "label"), DEATHS)
def test_a_mortality_label_is_served_as_deaths(
    catalogue: registry.Registry, source_id: str, label: str
) -> None:
    ds = catalogue.get(source_id)
    series = ds.condition_series(label)
    assert series and {s.measure for s in series} == {"deaths"}, [(s.label, s.measure) for s in series]
    assert ds.counts_deaths(label)  # the declared reason, in plain words


@pytest.mark.parametrize("source_id", ["cdc_nndss_annual_tables", "cdc_nndss_weekly"])
def test_every_other_label_stays_a_count_of_cases(catalogue: registry.Registry, source_id: str) -> None:
    ds = catalogue.get(source_id)
    declared = {label for sid, label in DEATHS if sid == source_id}
    for label in ds.condition_labels:
        if label in declared:
            continue
        assert ds.counts_deaths(label) is None
        assert "deaths" not in {s.measure for s in ds.condition_series(label)}, label


def test_a_death_question_can_be_answered_from_nndss(catalogue: registry.Registry) -> None:
    out = tools.suggest_datasets(
        catalogue, "How many influenza-associated pediatric deaths in Michigan in 2023?", fmt="json"
    )
    assert isinstance(out, dict)
    parts = {p["part"]: p for p in out["feasibility"]}
    assert parts["condition"]["status"] == "answerable" and "cdc_nndss_weekly" in parts["condition"]["detail"]
    assert "cdc_nndss_weekly" not in parts.get("measure", {}).get("detail", "")


def test_a_death_question_about_a_condition_counted_as_cases_still_names_the_gap(
    catalogue: registry.Registry,
) -> None:
    out = tools.suggest_datasets(catalogue, "How many deaths from C. auris in Michigan in 2023?", fmt="json")
    assert isinstance(out, dict)
    parts = {p["part"]: p for p in out["feasibility"]}
    assert parts["condition"]["status"] == "listed" and "not deaths" in parts["measure"]["detail"]


@pytest.mark.parametrize(
    ("source_id", "label"),
    [
        ("cdc_nndss_weekly", "COVID-19-associated pediatric mortality"),
        ("cdc_nndss_weekly", "Influenza-associated pediatric mortality"),
        ("cdc_nndss_annual_tables", "Influenza-\u200bassociated pediatric mortality"),
    ],
)
def test_pediatric_deaths_are_of_children_under_18(
    catalogue: registry.Registry, source_id: str, label: str
) -> None:
    for s in catalogue.get(source_id).condition_series(label):
        assert s.ages is not None and (s.ages.min, s.ages.max) == (0, 17)  # CDC's case definitions: <18 years
        assert s.no_gbd_measure and "every age" in s.no_gbd_measure  # no all-ages GBD call beside them


def test_varicella_deaths_have_no_age_limit(catalogue: registry.Registry) -> None:
    for s in catalogue.get("cdc_nndss_annual_tables").condition_series("Varicella mortality"):
        assert s.ages is None


@pytest.mark.parametrize(
    "question",
    ["influenza deaths among adults in Michigan in 2023", "COVID-19 deaths in Ohio in 2023"],
)
def test_children_s_deaths_never_answer_a_question_about_everyone(
    catalogue: registry.Registry, question: str
) -> None:
    assert "cdc_nndss_weekly" not in _direct_sources(catalogue, question)


def test_a_pediatric_death_question_in_plain_words_reaches_nndss(catalogue: registry.Registry) -> None:
    assert "cdc_nndss_weekly" in _direct_sources(catalogue, "pediatric COVID-19 deaths in Ohio in 2023")


def test_a_death_declaration_names_only_catalogued_labels(tmp_path: Path) -> None:
    from tests.contract_compatibility_helpers import _registry_copy

    root = _registry_copy(tmp_path / "repo", "cdc_nndss_weekly")
    contract = root / "contracts" / "cdc_nndss_weekly.odcs.yaml"
    text = contract.read_text(encoding="utf-8")
    contract.write_text(
        text.replace('{"COVID-19-associated pediatric mortality": "deaths', '{"Not a label": "deaths', 1),
        encoding="utf-8",
    )
    with pytest.raises(registry.RegistryError, match="countsDeaths names 'Not a label'"):
        registry.load_registry(root)


@pytest.mark.parametrize(
    ("mart", "source_id", "column"),
    [
        ("fct_cdc_nndss_weekly", "cdc_nndss_weekly", "condition"),
        ("fct_cdc_nndss_annual", "cdc_nndss_weekly", "condition"),
        ("fct_cdc_nndss_annual_tables", "cdc_nndss_annual_tables", "condition"),
    ],
)
def test_the_marts_name_the_mortality_rows_deaths_from_the_same_labels(
    catalogue: registry.Registry, mart: str, source_id: str, column: str
) -> None:
    """Each NNDSS mart's counts_what reads deaths for exactly the labels its source contract's countsDeaths names,
    so the marts and every view of them say deaths where the read path does (#1019)."""
    doc = yaml.safe_load((ROOT / "contracts" / "models" / f"{mart}.odcs.yaml").read_text(encoding="utf-8"))
    prop = next(p for p in doc["schema"][0]["properties"] if p["name"] == "counts_what")
    derived = next(c for c in prop["customProperties"] if c["property"] == "derivedBy")["value"]
    assert derived["otherwise"] == "cases"
    [case] = derived["cases"]
    assert case["then"] == "deaths" and case["when"]["column"] == column
    declared = {label for s, label in DEATHS if s == source_id}
    assert set(case["when"]["oneOf"]) == declared
    assert all(catalogue.get(source_id).counts_deaths(label) for label in declared)
    sql = (ROOT / "transform" / "models" / "marts" / f"{mart}.sql").read_text(encoding="utf-8")
    assert '"counts_what"' in sql


@pytest.mark.parametrize(
    ("contract", "source_id", "columns"),
    [
        ("cdc_nndss_weekly", "cdc_nndss_weekly", ("m1", "m2", "m3", "m4")),
        ("cdc_nndss_annual_tables", "cdc_nndss_annual_tables", ("cases",)),
        *(
            (f"models/{m}", "cdc_nndss_weekly", ("week_cases", "ytd_cases", "prior_year_ytd_cases"))
            for m in ("fct_cdc_nndss_weekly", "nndss_weekly_cases")
        ),
        *(
            (f"models/{m}", "cdc_nndss_weekly", ("ytd_cases", "restated_cases"))
            for m in ("fct_cdc_nndss_annual", "nndss_annual_cases")
        ),
        ("models/fct_cdc_nndss_annual_tables", "cdc_nndss_annual_tables", ("finalized_cases",)),
    ],
)
def test_the_count_columns_name_the_conditions_whose_counts_are_deaths(
    catalogue: registry.Registry, contract: str, source_id: str, columns: tuple[str, ...]
) -> None:
    """A reader of one count column, never of counts_what, is still told which conditions' counts are deaths."""
    ds = catalogue.get(source_id)
    declared = [x.replace("\u200b", "").casefold() for x in ds.condition_labels if ds.counts_deaths(x)]
    doc = yaml.safe_load((ROOT / "contracts" / f"{contract}.odcs.yaml").read_text(encoding="utf-8"))
    said = {p["name"]: p["description"].casefold() for p in doc["schema"][0]["properties"]}
    for column in columns:
        assert declared and all(label in said[column] for label in declared), column


@pytest.mark.parametrize(
    ("typed", "printed"),
    [
        ("influenza-associated pediatric mortality", "Influenza-\u200bassociated pediatric mortality"),
        ("COVID-19", "Coronavirus Disease 2019 (COVID-\u200b19), Total"),
    ],
)
def test_a_label_typed_without_the_zero_width_space_finds_the_printed_one(
    catalogue: registry.Registry, tmp_path: Path, typed: str, printed: str
) -> None:
    source = "cdc_nndss_annual_tables"
    rows = [_annual("Michigan", "7", header=printed), _annual("Guam", "\u2014", header=printed)]
    records = tmp_path / "rows.ndjson"
    write_ndjson(records, rows)
    fetched = raw_fetch("https://stacks.cdc.gov/view/cdc/251101", rows)
    build_snapshot(tmp_path / "lake", catalogue.get(source), [fetched], [records])
    engine = Engine(registry=catalogue, lake=tmp_path / "lake", hub=None, fetch_at_run_time=False)
    out = tools.get_series(
        catalogue, engine, condition=typed, locations=["Michigan"], source_id=source, fmt="json"
    )
    assert isinstance(out, dict)
    got = [dict(zip(out["columns"], r, strict=True)) for r in out["rows"]]
    assert [r["value"] for r in got] == [7], out
