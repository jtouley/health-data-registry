"""cdc_nwss_wval (CDC NWSS wastewater viral activity level for SARS-CoV-2, influenza A and RSV, data.cdc.gov
atcp-73re) through the real catalog.

Synthetic records only (hard rule 5): the values below are made up; the field names, the labels and the way
Socrata leaves an empty field out of a row are the publisher's.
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
DS = "cdc_nwss_wval"
URL = "https://data.cdc.gov/resource/atcp-73re.json"


def rec(site: str, pathogen: str, end: str, wval: str | None, category: str, **extra: str) -> dict[str, str]:
    """One Socrata row; an empty WVAL is left out of the row, as Socrata does."""
    row = {
        "state_territory": "Michigan",
        "counties_served": "Calhoun",
        "site": site,
        "population_served": "22600",
        "source": "State_Territory",
        "site_wval_category": category,
        "date_included_in_wval": "2024-12-10",
        "week_end": end,
        "pathogen_target": pathogen,
        "date_updated": "2026-11-30 11:00",
        **({"site_wval": wval} if wval is not None else {}),
    }
    return {**row, **extra}


RECORDS = [
    rec("ID:2377", "SARS-CoV-2", "2026-11-14", "4.22", "Low"),
    rec("ID:2377", "SARS-CoV-2", "2026-11-21", "25.78", "Very High"),
    rec("ID:2377", "RSV", "2026-11-21", "4.22", "Moderate"),  # the same WVAL is Low for SARS-CoV-2
    rec("ID:2377", "Influenza A virus", "2026-11-21", "0.0", "Very Low"),  # a real zero
    rec(
        "ID:114",
        "SARS-CoV-2",
        "2026-11-21",
        "1.0",
        "Very Low",
        state_territory="Ohio",
        counties_served="Franklin, Delaware",
        population_served="1000000",
        source="CDC_Verily, WastewaterSCAN",
    ),  # fmt: skip
    {
        k: v
        for k, v in rec("ID:98", "RSV", "2026-11-21", "2.0", "Low", state_territory="Guam").items()
        if k != "counties_served"
    },  # fmt: skip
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


def _mine(question: str) -> dict[str, str] | None:
    return next(
        (r for r in _rows(tools.suggest_datasets(_registry(), question)) if r["source_id"] == DS), None
    )


def test_a_wastewater_question_routes_here() -> None:
    """It fits on condition and measure; whether it covers a place stays unknown until its places are declared
    (#223), so it is never a "no"."""
    row = _mine("SARS-CoV-2 in wastewater")
    assert row is not None and row["can_answer"] == "unknown", row
    assert row["why"] == "this source doesn't declare which places it covers yet", row


def test_a_plain_covid_question_never_gets_wastewater_unasked() -> None:
    """A wastewater level names a virus but counts no cases (series asked_with). The question names no place, so
    only the asked_with gate can turn it away."""
    row = _mine("COVID-19 cases")
    assert row is None or (row["can_answer"] == "no" and "wastewater" in row["why"]), row


def test_get_series_reads_each_site_level_as_published_and_never_adds(
    real: tuple[Registry, Engine, Path, Any],
) -> None:
    """Asked about wastewater (the series' asked_with words), by sampling site."""
    reg, eng, _, _ = real
    out = tools.get_series(
        reg,
        eng,
        condition="SARS-CoV-2 in wastewater",
        locations=["ID:2377", "ID:114"],
        source_id=DS,
        fmt="json",
    )
    assert isinstance(out, dict), out
    at = {c: i for i, c in enumerate(out["columns"])}
    got = sorted((r[at["location"]], str(r[at["year"]]), r[at["value"]]) for r in out["rows"])
    assert got == [
        ("ID:114", "2026-11-21", 1.0),
        ("ID:2377", "2026-11-14", 4.22),
        ("ID:2377", "2026-11-21", 25.78),
    ]
    assert {r[at["source_id"]] for r in out["rows"]} == {DS}
    assert {r[at["measure"]] for r in out["rows"]} == {"estimate"}


def test_cdc_s_own_names_reach_its_labels() -> None:
    """Synonyms from CDC's own WVAL page and dataset tags (the semantic model's condition_synonyms)."""
    reg = _registry()
    ds = reg.get(DS)
    assert tools.catalogued_labels(reg, ds, "COVID-19") == ["SARS-CoV-2"]
    assert tools.catalogued_labels(reg, ds, "influenza A") == ["Influenza A virus"]
    assert tools.catalogued_labels(reg, ds, "respiratory syncytial virus") == ["RSV"]


def test_a_state_question_is_told_the_table_is_by_sampling_site() -> None:
    row = _mine("COVID-19 wastewater in Michigan")
    assert row is not None and row["can_answer"] == "no", row
    assert (
        "wastewater sampling sites (each the area draining to one sewage plant) only, not state" in row["why"]
    )


def test_a_virus_alone_pinned_here_gets_the_level_named_for_what_it_is(
    real: tuple[Registry, Engine, Path, Any],
) -> None:
    """The maintainer's decision of 9 Dec 2026: a clinician who names this source gets its level for a bare virus
    name, as published, with what it is and what it is not (the contract's measureMeaning on site_wval) and a next
    step to the sources that count the virus's cases, found in the catalog (its COVID-19 alias)."""
    reg, eng, _, _ = real
    out = tools.get_series(reg, eng, condition="SARS-CoV-2", locations=["ID:2377"], source_id=DS, fmt="json")
    assert isinstance(out, dict) and "refused" not in out, out
    at = {c: i for i, c in enumerate(out["columns"])}
    assert sorted((str(r[at["year"]]), r[at["value"]]) for r in out["rows"]) == [
        ("2026-11-14", 4.22),
        ("2026-11-21", 25.78),
    ]
    assert {r[at["condition"]] for r in out["rows"]} == {reg.get(DS).semantic.series[0].label}
    is_, is_not = reg.get(DS).contract.column("site_wval").meaning or ("", "")
    assert "compared with that site's own usual low level" in is_
    assert is_not.startswith("Not a case count and not a rate")
    assert f"{DS}: what this figure is: {is_}" in out["notes"]
    assert f"{DS}: what it is not: {is_not}" in out["notes"]
    step = next(n for n in out["notes"] if n.startswith("Next step:"))
    counted = {ds.id for ds, s in tools.series_for(reg, "COVID-19") if s.measure == "cases"}
    assert counted and all(f"({sid})" in step for sid in counted), step
    assert "ask get_series for 'COVID-19' without source_id" in step  # the name those sources answer to
    assert f"({DS})" not in step


def test_a_virus_alone_never_gets_the_wastewater_level_unpinned(
    real: tuple[Registry, Engine, Path, Any],
) -> None:
    """#350's protection, kept for a question that names no source: a bare virus name never gets the level."""
    reg, eng, _, _ = real
    out = tools.get_series(reg, eng, condition="SARS-CoV-2", locations=["ID:2377"], fmt="json")
    assert isinstance(out, dict) and out.get("refused") == "unknown_condition", out
    assert not out.get("rows"), out
    hint = next(h for h in out["nearest_served"] if DS in h)
    assert "ask for 'SARS-CoV-2 wastewater' to see it" in hint, out
    assert all(ds.id != DS for ds, _ in tools.series_for(reg, "COVID-19"))


def test_a_published_zero_stays_zero(real: tuple[Registry, Engine, Path, Any]) -> None:
    reg, eng, _, _ = real
    out = tools.get_series(
        reg, eng, condition="Influenza A virus wastewater", locations=["ID:2377"], source_id=DS, fmt="json"
    )
    assert isinstance(out, dict), out
    at = {c: i for i, c in enumerate(out["columns"])}
    assert [r[at["value"]] for r in out["rows"]] == [0.0]


def test_one_figure_for_a_whole_state_is_refused_not_made_from_its_sites(
    real: tuple[Registry, Engine, Path, Any],
) -> None:
    """Michigan has two levels in one week (two viruses at one site is pinned out; two sites would be the same):
    the metric reads one cell and never adds or averages: each site's level comes back on its own row, with a
    note, and no state-wide figure is made from them (ADR 0018)."""
    _, eng, _, _ = real
    out = eng.query_metric(
        DS,
        "site_wastewater_viral_activity_level",
        filters={"place": "Michigan", "week_ending": "2026-11-21"},
    )
    assert isinstance(out, dict), out
    assert sorted(r[0] for r in out["rows"]) == [0.0, 4.22, 25.78]
    assert "never added up or averaged" in out["method"]
    # Each row carries the breakdown that tells it apart from the others (the site), after the figure.
    told = [i for i, c in enumerate(out["columns"]) if c.startswith("breakdown_")]
    assert told and len({tuple(r[i] for i in told) for r in out["rows"]}) == len(out["rows"])


def test_a_state_lists_its_sites_with_category_and_empty_counties_stay_empty(
    real: tuple[Registry, Engine, Path, Any],
) -> None:
    _, eng, _, _ = real
    out = tools.query_sql(
        eng,
        f"SELECT site, pathogen_target, site_wval, site_wval_category, counties_served, population_served FROM {DS} "
        "WHERE state_territory = 'Guam'",
        fmt="json",
    )
    assert isinstance(out, dict), out
    assert out["rows"] == [["ID:98", "RSV", 2.0, "Low", None, 22600]]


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
        rec("ID:7", "Norovirus GII", "2026-11-21", "3.0", "Low"),
        rec("ID:7", "SARS-CoV-2", "2026-11-20", "3.0", "Low"),  # a Friday
        rec("ID:8", "SARS-CoV-2", "2026-11-21", None, "Limited/No Data"),
        rec("ID:9", "RSV", "2026-11-21", "9.0", "Moderate"),  # Very High on CDC's RSV cut-offs
        rec("ID:9", "Influenza A virus", "2026-11-21", "1.0", "Very Low", date_updated="2026-12-04 11:00"),
    ]
    _, _, _, m = _build(tmp_path, bad)
    status = {r["test"]: r["status"] for r in m.quality["results"]}
    for rule in (
        "pathogen_codes",
        "week_end_is_a_saturday",
        "category_codes",
        "category_matches_cdc_cutoffs",
        "one_run_per_load",
    ):
        assert status[rule] == "warn", rule


def test_a_virus_with_no_level_is_reported(tmp_path: Path) -> None:
    """RSV's rows are still there but none has a level: the column checks pass, and only the per-virus rule
    notices that RSV's questions would go unanswered."""
    rsv_empty = [
        {k: v for k, v in r.items() if k != "site_wval"} if r["pathogen_target"] == "RSV" else r
        for r in RECORDS
    ]
    _, _, _, m = _build(tmp_path, rsv_empty)
    status = {r["test"]: r["status"] for r in m.quality["results"]}
    assert status["every_virus_has_a_wval"] == "warn"
    assert status["fill_rate_site_wval"] == "pass"
