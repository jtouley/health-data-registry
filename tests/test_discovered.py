"""find_unloaded_data (discovered.py, ADR 0025): a synthetic discovery run and Michigan index, read locally or from
a faked hub download; nothing is fetched."""

from __future__ import annotations

import csv
import json
import re
from datetime import date
from pathlib import Path
from typing import Any

import pytest

from health_data_registry import discovered, discovery, tools
from health_data_registry.registry import Registry, load_registry

ROOT = Path(__file__).resolve().parents[1]
TODAY = date(2026, 12, 17)


@pytest.fixture(scope="module")
def registry() -> Registry:
    return load_registry(ROOT)


@pytest.fixture(scope="module")
def config() -> discovery.Config:
    return discovery.load_config(ROOT)


def _candidate(
    i: str, name: str, description: str = "Weekly counts by state.", **over: Any
) -> dict[str, Any]:
    return {"domain": "data.cdc.gov", "id": i, "name": name, "description": description,
            "columns": over.get("columns", ["state", "week", "cases"]), "updated": over.get("updated", "2026-12-10T00:00:00.000Z"),
            "category": "Surveillance", "license": "Public Domain", "link": f"https://data.cdc.gov/d/{i}"}  # fmt: skip


def _scored(config: discovery.Config, i: str, name: str, **over: Any) -> dict[str, Any]:
    row = {
        "id": i, "domain": "data.cdc.gov", "name": name, "infectious": "0.99", "role": "surveillance",
        "role_p": "0.9", "population_level": "0.98", "suppression": "0.8", "usefulness": "3.5",
        "updated": "2026-12-10T00:00:00.000Z", "link": f"https://data.cdc.gov/d/{i}", "known": "false",
        "description_cut": "false", "screened_at": "2026-12-17T03:50:00+00:00", "model": config.model,
        "screen_version": config.screen_version,
    }  # fmt: skip
    return row | over


def _write(folder: Path, config: discovery.Config, scored: list[dict[str, Any]], cands: list[dict[str, Any]],
           michigan: list[dict[str, str]] | None = None) -> None:  # fmt: skip
    latest = folder / "discovery" / "latest"
    latest.mkdir(parents=True)
    with (latest / "scored.csv").open("w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=config.columns(), extrasaction="ignore")
        w.writeheader()
        w.writerows(scored)
    (latest / "candidates.json").write_text(json.dumps(cands), encoding="utf-8")
    (latest / "run.json").write_text(
        json.dumps({"started_at": "2026-12-17T03:41:00+00:00"}), encoding="utf-8"
    )
    if michigan is not None:
        (folder / "latest").mkdir()
        with (folder / "latest" / "sources.csv").open("w", encoding="utf-8", newline="") as f:
            w = csv.DictWriter(f, fieldnames=list(michigan[0]))
            w.writeheader()
            w.writerows(michigan)


MICHIGAN = [
    {"jurisdiction": "Detroit", "level": "city", "publisher": "Detroit Health Department",
     "name": "Measles Dashboard", "url": "https://example.detroitmi.gov/measles", "platform": "tableau",
     "topics": "measles; MMR coverage", "geography": "City of Detroit", "years": "2019-2026",
     "update_cadence": "monthly", "access": "browser_only", "export_route": "", "suppression_notes": "'<6' cells",
     "terms_or_licence_as_stated": "none stated", "priority": "1"},
]  # fmt: skip


@pytest.fixture
def lake(tmp_path: Path, config: discovery.Config) -> Path:
    scored = [
        _scored(config, "aaaa-0001", "Weekly influenza hospital admissions"),
        _scored(config, "aaaa-0002", "NNDSS weekly", known="true"),
        _scored(config, "aaaa-0003", "COVID-19 Case Surveillance Public Use Data", population_level="0.9"),
        _scored(config, "aaaa-0004", "Hospital respiratory data (preliminary)", overlap_source="cdc_nhsn_hrd",
                overlap_shared="322", overlap_of="322", usefulness="3.6"),
        _scored(config, "aaaa-0005", "Old salmonella table", screen_version="older", updated="2019-01-02T00:00:00.000Z"),
    ]  # fmt: skip
    cands = [
        _candidate("aaaa-0001", "Weekly influenza hospital admissions", "Influenza admissions by state; counts under 10 suppressed."),
        _candidate("aaaa-0002", "NNDSS weekly"),
        _candidate("aaaa-0003", "COVID-19 Case Surveillance Public Use Data", "One row per case.", columns=["case_id", "sex"]),
        _candidate("aaaa-0004", "Hospital respiratory data (preliminary)", "Respiratory admissions."),
        _candidate("aaaa-0005", "Old salmonella table", "Salmonellosis.", updated="2019-01-02T00:00:00.000Z"),
    ]  # fmt: skip
    _write(tmp_path / discovered.LOCAL_DIR, config, scored, cands, MICHIGAN)
    return tmp_path


def _rows(out: Any) -> list[dict[str, Any]]:
    assert isinstance(out, dict) and "rows" in out, out
    return [dict(zip(out["columns"], r, strict=True)) for r in out["rows"]]


def test_what_isnt_loaded_reads_as_a_colleague_would_say_it(registry: Registry, lake: Path) -> None:
    out = tools.find_unloaded_data(registry, fmt="json", lake=lake, today=TODAY)
    rows = {r["source"]: r for r in _rows(out)}
    assert "NNDSS weekly" not in rows  # already loaded
    flu = rows["Weekly influenza hospital admissions"]
    assert flu["published_by"] == "CDC (Surveillance)" and flu["what_it_is"].startswith(
        "Influenza admissions"
    )
    assert flu["how_current"] == "Last updated in December 2026."
    assert flu["automated_suggestion"].startswith("An automated screen rated this ")
    assert flu["automated_suggestion"].endswith("; not yet reviewed by a person.")
    assert flu["small_counts"].startswith("Its description may say small counts are hidden")
    assert flu["loaded_here"] == "No." and flu["one_row_per_person"].startswith("No:")
    same = rows["Hospital respiratory data (preliminary)"]
    hrd = registry.get("cdc_nhsn_hrd").entry.title
    assert same["loaded_here"].startswith(f"Not under this name, but possibly the same data as {hrd}")
    assert "weren't compared" in same["loaded_here"]
    old = rows["Old salmonella table"]
    assert old["how_current"] == "Not updated since January 2019."
    assert old["automated_suggestion"] == "Not yet rated by the automated screen."
    assert old["one_row_per_person"].startswith("Not yet checked")  # no current answer: fails closed
    assert any("not checked by a person" in n for n in out["notes"])
    assert any("December 17, 2026" in n for n in out["notes"])
    # The raw values stay in JSON only, beside the plain words.
    assert flu["usefulness"] == 3.5 and flu["currency"] == "recent" and flu["dataset_id"] == "aaaa-0001"


def test_plain_text_has_no_codes_or_scores(registry: Registry, lake: Path) -> None:
    text = tools.find_unloaded_data(registry, fmt="csv", lake=lake, today=TODAY)
    assert isinstance(text, str)
    header = text.splitlines()[0].split(",")
    assert header == discovered.COLUMNS
    words = re.sub(r"https://\S+", "", text)  # a link may hold the publisher's own id, which is fine
    for code in (
        "aaaa-0001",
        "cdc_nhsn_hrd",
        "3.5",
        "0.99",
        "screen_version",
        "possibly_person_level",
        "recent,",
    ):
        assert code not in words, code


def test_a_possibly_person_level_dataset_shows_its_name_and_columns_only(
    registry: Registry, lake: Path
) -> None:
    rows = {
        r["source"]: r for r in _rows(tools.find_unloaded_data(registry, fmt="json", lake=lake, today=TODAY))
    }
    case = rows[
        "COVID-19 Case Surveillance Public Use Data"
    ]  # the publisher's own words, whatever the screen said
    assert (
        case["what_it_is"]
        == "Not described here, as it may hold one row per person. Its columns: case_id, sex."
    )
    assert case["one_row_per_person"].startswith("Possibly: the publisher's own description suggests it")
    assert case["small_counts"] == "" and case["link"] and case["possibly_person_level"] is True


def test_the_michigan_list_is_labelled_as_the_maintainers(registry: Registry, lake: Path) -> None:
    rows = _rows(tools.find_unloaded_data(registry, topic="measles", fmt="json", lake=lake, today=TODAY))
    assert [r["source"] for r in rows] == ["Measles Dashboard"]
    assert rows[0]["automated_suggestion"] == f"From {discovered.MICHIGAN_INDEX}, not an automated screen."
    assert rows[0]["small_counts"] == "The maintainer's list says: '<6' cells."
    assert rows[0]["how_current"] == "The maintainer's list says: monthly."


def test_a_topic_narrows_and_ranks(registry: Registry, lake: Path) -> None:
    rows = _rows(
        tools.find_unloaded_data(registry, topic="influenza hospital", fmt="json", lake=lake, today=TODAY)
    )
    assert rows[0]["source"] == "Weekly influenza hospital admissions"
    assert all("Measles" not in r["source"] for r in rows)
    capped = _rows(tools.find_unloaded_data(registry, limit=1, fmt="json", lake=lake, today=TODAY))
    assert len(capped) == 1


def test_how_current_uses_the_publishers_own_words(config: discovery.Config) -> None:
    said = discovered.how_current("2026-09-17T00:00:00.000Z", "Weekly", "CDC", TODAY, config)
    assert said == "CDC says weekly; last updated in September 2026."
    assert discovered.how_current("", "", "CDC", TODAY, config) == "CDC doesn't say when it was last updated."


def test_no_index_is_a_plain_refusal_with_a_next_step(
    registry: Registry, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(discovered.TOKEN_ENV, raising=False)
    out = tools.find_unloaded_data(registry, fmt="json", lake=tmp_path, today=TODAY)
    assert isinstance(out, dict) and out["refused"] == "no_discovery_index" and out["next_step"]


def test_the_hub_copy_is_read_when_there_is_no_local_one(
    tmp_path: Path, config: discovery.Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(discovered.TOKEN_ENV, "hf_test_not_real")
    calls: list[str] = []

    def download(repo: str, token: str, local: Path) -> None:
        calls.append(repo)
        _write(
            local,
            config,
            [_scored(config, "bbbb-0001", "Hub dataset")],
            [_candidate("bbbb-0001", "Hub dataset")],
        )

    discovered._read_at.clear()
    index = discovered.read_index(tmp_path, downloader=download)
    assert index is not None and index.where == "hub" and index.scored[0]["id"] == "bbbb-0001"
    assert calls and calls[0].endswith("/health-data-registry-ops-source-index")
    assert discovered.read_index(tmp_path, downloader=download) is not None and len(calls) == 1  # cached


def test_a_hub_that_cant_be_read_gives_no_index(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(discovered.TOKEN_ENV, "hf_test_not_real")

    def refuse(repo: str, token: str, local: Path) -> None:
        raise RuntimeError("not private")

    discovered._read_at.clear()
    assert discovered.read_index(tmp_path, downloader=refuse) is None
