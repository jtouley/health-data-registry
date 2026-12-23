"""find_unloaded_data (discovered.py, ADR 0025): a synthetic discovery run and Michigan index, read locally or from
a faked hub download; nothing is fetched."""

from __future__ import annotations

import csv
import json
import re
from collections.abc import Callable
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
    return discovery.load_config()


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
    assert flu["small_counts"].startswith(
        "An automated reading of its description suggests small counts are hidden"
    )
    assert flu["loaded_here"] == "No."
    # Not flagged is the screen's reading, labelled as such, never a bare "No" (ADR 0025).
    assert flu["one_row_per_person"].startswith("Probably not, by an automated reading")
    assert flu["one_row_per_person"].endswith(discovered.CHECK_PAGE)
    same = rows["Hospital respiratory data (preliminary)"]
    hrd = registry.get("cdc_nhsn_hrd").entry.title
    assert same["loaded_here"].startswith(f"Not under this name, but possibly the same data as {hrd}")
    assert "their column names match" in same["loaded_here"] and "weren't compared" in same["loaded_here"]
    old = rows["Old salmonella table"]
    assert old["how_current"] == "Not updated since January 2019."
    assert old["automated_suggestion"] == "Not yet rated by the automated screen."
    assert old["one_row_per_person"].startswith("Not yet checked")  # no current answer: fails closed
    assert isinstance(out, dict) and any(discovered.NOT_REVIEWED in n for n in out["notes"])
    assert "CDC's data portal was last checked on December 17, 2026." in out["notes"]
    assert out["notes"][0].startswith("5 public data sources not yet loaded here, most relevant first.")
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
    assert case["what_it_is"] == f"{discovered.WITHHELD} Its columns: case_id, sex."
    assert case["one_row_per_person"].startswith(
        "Possibly: the publisher's own wording (its name, description"
    )
    # Name and columns only (ADR 0025): the description and the link are withheld, as the module says.
    assert case["small_counts"] == "" and case["link"] == "" and case["possibly_person_level"] is True


def test_an_unloaded_dashboard_is_listed_and_a_held_one_is_not(registry: Registry, lake: Path) -> None:
    folder = lake / discovered.LOCAL_DIR / "dashboards" / "latest"
    folder.mkdir(parents=True)
    with (folder / "dashboards.csv").open("w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(
            f,
            fieldnames=[
                "page_url",
                "page_title",
                "dashboard_url",
                "platform",
                "first_seen",
                "held_by",
                "publisher",
            ],
        )
        w.writeheader()
        w.writerow(
            {
                "page_url": "https://www.example.gov/health/toy",
                "page_title": "Toy immunizations dashboard",
                "dashboard_url": "https://tableau.example.gov/views/ToyDashboard/Main",
                "platform": "tableau",
                "first_seen": "2026-12-16",
                "held_by": "",
                "publisher": "Example state health department",
            }
        )
        w.writerow(
            {
                "page_url": "https://www.example.gov/health/held",
                "page_title": "Held dashboard",
                "dashboard_url": "https://tableau.example.gov/views/Held/Main",
                "platform": "tableau",
                "first_seen": "2026-12-16",
                "held_by": "held_dashboard",
                "publisher": "Example state health department",
            }
        )
        w.writerow(
            {
                "page_url": "https://www.example.gov/health/toy-city",
                "page_title": "Toy city dashboard",
                "dashboard_url": "https://dash.city.example.gov/views/Toy/Main",
                "platform": "tableau",
                "first_seen": "2026-12-16",
                "held_by": "",
                "publisher": "Example city health department",
            }
        )
        w.writerow(
            {
                "page_url": "https://www.example.gov/health/toy-path",
                "page_title": "Toy path dashboard",
                "dashboard_url": "https://example.invalid/city.example.gov/views/Toy/Main",
                "platform": "tableau",
                "first_seen": "2026-12-16",
                "held_by": "",
                "publisher": "Example state health department",
            }
        )
    rows = {
        r["source"]: r for r in _rows(tools.find_unloaded_data(registry, fmt="json", lake=lake, today=TODAY))
    }
    toy = rows["Toy immunizations dashboard"]
    assert toy["loaded_here"] == "No."
    assert toy["link"].endswith("/views/ToyDashboard/Main")
    assert toy["published_by"] == "Example state health department"
    assert "weekly dashboard scan" in toy["automated_suggestion"]
    assert rows["Toy city dashboard"]["published_by"] == "Example city health department"
    assert toy["last_updated"] is None and toy["first_seen"] == "2026-12-16"
    assert toy["how_current"].startswith("Not known")
    assert "Held dashboard" not in rows
    text = tools.find_unloaded_data(registry, fmt="csv", lake=lake, today=TODAY)
    assert isinstance(text, str) and "failures.json" not in text and "held_by" not in text


def test_the_views_of_one_workbook_are_one_row_with_its_tabs(registry: Registry, lake: Path) -> None:
    folder = lake / discovered.LOCAL_DIR / "dashboards" / "latest"
    folder.mkdir(parents=True)
    book = "https://tableau.example.gov/views/ToyDashboard"
    with (folder / "dashboards.csv").open("w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=["page_title", "dashboard_url", "platform", "workbook", "tabs"])
        w.writeheader()
        for view in ("Main", "Notes"):
            row = {"page_title": "Toy", "dashboard_url": f"{book}/{view}", "platform": "tableau"}
            w.writerow(row | {"workbook": book, "tabs": "Main; Zoonoses"})
    [row] = _rows(tools.find_unloaded_data(registry, topic="zoonoses", fmt="json", lake=lake, today=TODAY))
    assert "Its tabs: Main; Zoonoses." in row["what_it_is"] and "2 views" in row["what_it_is"]


def test_the_michigan_list_is_labelled_as_the_maintainers(registry: Registry, lake: Path) -> None:
    out = tools.find_unloaded_data(registry, topic="measles", fmt="json", lake=lake, today=TODAY)
    rows = _rows(out)
    assert [r["source"] for r in rows] == ["Measles Dashboard"]
    assert isinstance(out, dict) and out["notes"][0].startswith(
        "1 public data source not yet loaded here that matches 'measles'. "
    )
    assert rows[0]["what_it_is"] == "Covers measles; MMR coverage. Area: City of Detroit. Years: 2019-2026."
    # The list doesn't say whether it holds one row per person: said as not checked, null in JSON, never blank.
    assert (
        rows[0]["one_row_per_person"]
        == f"Not checked: the maintainer's list doesn't say. {discovered.CHECK_PAGE}"
    )
    assert rows[0]["possibly_person_level"] is None and rows[0]["link"]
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
    assert said == 'CDC says "Weekly"; last updated in September 2026.'
    # The publisher's case is kept (MMWR stays MMWR), and a domain standing in for its name isn't capitalised.
    said = discovered.how_current("2026-09-17T00:00:00.000Z", "per MMWR week", "data.cdc.gov", TODAY, config)
    assert said == 'data.cdc.gov says "per MMWR week"; last updated in September 2026.'
    assert discovered.how_current("2019-01-02", "", "CDC", TODAY, config) == "Not updated since January 2019."
    assert discovered.how_current("", "", "CDC", TODAY, config) == "CDC doesn't say when it was last updated."


def _forget_hub() -> None:
    discovered._read_at.clear()
    discovered._refused.clear()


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

    _forget_hub()
    index = discovered.read_index(tmp_path, downloader=download)
    assert index is not None and index.where == "hub" and index.scored[0]["id"] == "bbbb-0001"
    assert calls and calls[0].endswith("/health-data-registry-ops-source-index")
    assert discovered.read_index(tmp_path, downloader=download) is not None and len(calls) == 1  # cached


def test_a_hub_that_cant_be_read_gives_no_index(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(discovered.TOKEN_ENV, "hf_test_not_real")

    def refuse(repo: str, token: str, local: Path) -> None:
        raise RuntimeError("not reached")

    _forget_hub()
    assert discovered.read_index(tmp_path, downloader=refuse) is None


def _hub_lake(tmp_path: Path, config: discovery.Config) -> Callable[[str, str, Path], None]:
    def download(repo: str, token: str, local: Path) -> None:
        _write(
            local,
            config,
            [_scored(config, "bbbb-0001", "Hub dataset")],
            [_candidate("bbbb-0001", "Hub dataset")],
        )

    return download


def test_the_hosted_server_never_reads_a_local_copy(
    registry: Registry, lake: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """hosted.py: never a local lake. The tool reads the engine's lake, and on the hosted engine skips the local tier,
    even when HDR_LAKE (or the per-user folder) holds a copy."""
    from health_data_registry.query import Engine

    monkeypatch.delenv(discovered.TOKEN_ENV, raising=False)
    monkeypatch.setenv("HDR_LAKE", str(lake))
    hosted = Engine(registry=registry, lake=tmp_path / "no-local-lake", hosted=True)
    out = tools.find_unloaded_data(registry, hosted, fmt="json", today=TODAY)
    assert isinstance(out, dict) and out["refused"] == "no_discovery_index"
    hosted_on_a_lake_with_a_copy = Engine(registry=registry, lake=lake, hosted=True)
    out = tools.find_unloaded_data(registry, hosted_on_a_lake_with_a_copy, fmt="json", today=TODAY)
    assert isinstance(out, dict) and out["refused"] == "no_discovery_index"
    local = Engine(registry=registry, lake=lake)
    assert _rows(tools.find_unloaded_data(registry, local, fmt="json", today=TODAY))


def test_a_hub_dataset_that_isnt_private_is_refused_and_the_refusal_held(
    registry: Registry, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from health_data_registry.private import PrivateRefused

    monkeypatch.setenv(discovered.TOKEN_ENV, "hf_test_not_real")
    calls: list[str] = []

    def public(repo: str, token: str, local: Path) -> None:
        calls.append(repo)
        raise PrivateRefused("hub_not_private", f"{repo} is not a private dataset")

    _forget_hub()
    monkeypatch.setattr(discovered, "_hf_download", public)
    out = tools.find_unloaded_data(registry, fmt="json", lake=tmp_path, today=TODAY)
    assert isinstance(out, dict) and out["refused"] == "discovery_index_refused" and out["next_step"]
    text = tools.find_unloaded_data(registry, fmt="csv", lake=tmp_path, today=TODAY)
    assert isinstance(text, str) and "discovery_index_refused" not in text and "private store" in text
    assert len(calls) == 1  # held: the hub isn't asked again on every question


def test_a_refused_token_is_reported_as_such_and_held(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from health_data_registry.private import PrivateRefused

    class Response:
        status_code = 401

    class Refused(Exception):
        response = Response()

    monkeypatch.setenv(discovered.TOKEN_ENV, "hf_test_not_real")
    calls: list[str] = []

    def refuse(repo: str, token: str, local: Path) -> None:
        calls.append(repo)
        raise Refused("401")

    _forget_hub()
    for _ in range(2):
        with pytest.raises(PrivateRefused) as e:
            discovered.read_index(tmp_path, downloader=refuse)
        assert e.value.code == "hub_token_refused"
    assert len(calls) == 1
    monkeypatch.setenv(discovered.TOKEN_ENV, "hf_test_renewed")  # a renewed token is tried at once
    assert discovered.read_index(tmp_path, downloader=lambda *_: None) is None


def test_a_failed_refresh_keeps_the_last_copy_and_backs_off(
    tmp_path: Path, config: discovery.Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(discovered.TOKEN_ENV, "hf_test_not_real")
    calls: list[str] = []
    good = _hub_lake(tmp_path, config)

    def flaky(repo: str, token: str, local: Path) -> None:
        calls.append(repo)
        if len(calls) > 1:
            raise RuntimeError("not reached")
        good(repo, token, local)

    _forget_hub()
    assert discovered.read_index(tmp_path, downloader=flaky) is not None
    for repo in list(discovered._read_at):
        discovered._read_at[repo] -= discovered.HUB_TTL_S  # the hour has passed
    again = discovered.read_index(tmp_path, downloader=flaky)
    assert again is not None and again.scored[0]["id"] == "bbbb-0001" and len(calls) == 2
    assert discovered.read_index(tmp_path, downloader=flaky) is not None and len(calls) == 2  # backs off


def test_the_hub_copy_is_owner_only(
    tmp_path: Path, config: discovery.Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(discovered.TOKEN_ENV, "hf_test_not_real")
    _forget_hub()
    assert discovered.read_index(tmp_path, downloader=_hub_lake(tmp_path, config)) is not None
    cache = tmp_path / discovered.HUB_CACHE
    for folder in (tmp_path / "ops", cache.parent, cache):
        assert folder.stat().st_mode & 0o777 == 0o700, folder
    files = [f for f in cache.rglob("*") if f.is_file()]
    assert files and all(f.stat().st_mode & 0o777 == 0o600 for f in files)


def test_a_slow_hub_read_stops_at_the_calls_deadline(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import threading

    from health_data_registry import deadline

    monkeypatch.setenv(discovered.TOKEN_ENV, "hf_test_not_real")
    release = threading.Event()

    def slow(repo: str, token: str, local: Path) -> None:
        release.wait(10)

    _forget_hub()
    try:
        with deadline.call_deadline(0.2), pytest.raises(deadline.DeadlineExceeded):
            discovered.read_index(tmp_path, downloader=slow)
    finally:
        release.set()
    for _ in range(100):
        if not deadline.stragglers():
            break
        threading.Event().wait(0.05)


def test_a_short_topic_still_narrows_the_list(
    registry: Registry, tmp_path: Path, config: discovery.Config
) -> None:
    _write(tmp_path / discovered.LOCAL_DIR, config,
           [_scored(config, "cccc-0001", "TB cases by state"), _scored(config, "cccc-0002", "Influenza admissions")],
           [_candidate("cccc-0001", "TB cases by state"), _candidate("cccc-0002", "Influenza admissions")])  # fmt: skip
    rows = _rows(tools.find_unloaded_data(registry, topic="TB", fmt="json", lake=tmp_path, today=TODAY))
    assert [r["source"] for r in rows] == ["TB cases by state"]
    out = tools.find_unloaded_data(registry, topic="measles", fmt="json", lake=tmp_path, today=TODAY)
    assert isinstance(out, dict) and out["message"].startswith(
        "No public data not yet loaded here matches 'measles'."
    )


def test_both_lists_rank_on_their_own_scale(registry: Registry, lake: Path, config: discovery.Config) -> None:
    rows = _rows(tools.find_unloaded_data(registry, limit=2, fmt="json", lake=lake, today=TODAY))
    assert rows[1]["source"] == "Measles Dashboard"  # the best of each list, side by side
    index = discovered.Index(scored=[_scored(config, "dddd-0001", "Not useful", usefulness="0")])
    (row,) = discovered.discovered_rows(index, config, topic=None, today=TODAY, agencies={}, titles={})
    assert row.rank == 0.0 and row.codes["usefulness"] == 0.0  # a real 0 is a score, not "no score"


def test_rows_kept_from_an_earlier_run_say_so_and_fail_closed(
    registry: Registry, tmp_path: Path, config: discovery.Config
) -> None:
    folder = tmp_path / discovered.LOCAL_DIR
    _write(folder, config,
           [_scored(config, "eeee-0001", "Kept, cleared before", possibly_person_level="False"),
            _scored(config, "eeee-0002", "Kept, never cleared")], [])  # fmt: skip
    (folder / discovered.RUN).write_text(
        json.dumps(
            {"started_at": "2026-12-17T03:41:00+00:00", "listings_failed": {"data.cdc.gov": "timed out"}}
        ),
        encoding="utf-8",
    )
    out = tools.find_unloaded_data(registry, fmt="json", lake=tmp_path, today=TODAY)
    rows = {r["source"]: r for r in _rows(out)}
    cleared = rows["Kept, cleared before"]
    assert cleared["what_it_is"].startswith("The publisher's description wasn't kept from an earlier check")
    assert cleared["possibly_person_level"] is False and cleared["link"]
    kept = rows["Kept, never cleared"]
    assert kept["possibly_person_level"] is True and kept["one_row_per_person"].startswith(
        "Not fully checked"
    )
    assert kept["link"] == ""
    assert isinstance(out, dict) and any("couldn't be listed on the last check" in n for n in out["notes"])
    assert not any("was last checked" in n for n in out["notes"])


def test_a_michigan_source_whose_wording_suggests_one_row_per_person_is_marked(
    tmp_path: Path, config: discovery.Config
) -> None:
    index = discovered.Index(
        michigan=[MICHIGAN[0] | {"name": "Measles line list", "url": "https://example.org/x"}]
    )
    (row,) = discovered.michigan_rows(index, config, topic=None)
    assert row.codes["possibly_person_level"] is True and row.plain["link"] == ""
    assert row.plain["what_it_is"] == discovered.WITHHELD
    bare = discovered.Index(michigan=[{"name": "Bare", "priority": ""}])
    (row,) = discovered.michigan_rows(bare, config, topic=None)
    assert row.plain["what_it_is"] == "The maintainer's list doesn't describe it."
    assert row.plain["how_current"] == "The maintainer's list doesn't say how often it's updated."


def test_without_the_settings_the_list_is_refused_in_plain_words(
    registry: Registry, lake: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("HDR_SETTINGS_DIR")
    out = tools.find_unloaded_data(registry, fmt="json", lake=lake, today=TODAY)
    assert isinstance(out, dict) and out["refused"] == "no_discovery_settings" and out["next_step"]
    assert (
        "kept privately" in out["message"] and "yaml" not in out["message"] and "HDR_" not in out["message"]
    )
