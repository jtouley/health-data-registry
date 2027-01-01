"""Dataset discovery (discovery.py, ADR 0025): synthetic listings and screen replies only, every HTTP call faked."""

from __future__ import annotations

import json
import traceback
from collections.abc import Mapping
from dataclasses import replace
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import pytest
import yaml

from health_data_registry import discovery, fetch
from health_data_registry.discovery import Candidate, Config, DiscoveryError, ScreenError, ScreenStopped

ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 12, 17, 12, 0, tzinfo=UTC)
KEY = "test-key-not-real"


# A synthetic config: the real settings are private (private_settings.py), and none of these tests reads them.
SYNTHETIC: dict[str, Any] = {
    "version": 1,
    "portals": ["data.cdc.gov"],
    "catalog_api": {"url": "https://{portal}/api/catalog/v1", "page_size": 100, "max_pages": 50},
    "screen": {
        "url": "https://generativelanguage.googleapis.com/v1beta/decisions",
        "model": "test-model",
        "description_chars": 2000,
        "max_columns": 60,
        "max_per_run": 1500,
        "max_retries": 5,
        "max_wait_seconds": 300,
        "max_run_minutes": 120,
        "questions": {
            "infectious": {"type": "noul", "instructions": "About infectious disease?"},
            "role": {"type": "choice", "instructions": "Its role?",
                     "criteria": {"surveillance": "Counts.", "unrelated": "Not related."}},
            "population_level": {"type": "noul", "instructions": discovery.PERSON_LEVEL_QUESTION},
            "suppression": {"type": "noul", "instructions": "Small counts suppressed?"},
            "usefulness": {"type": "score", "instructions": "How useful?",
                           "criteria": ["None.", "Marginal.", "Some.", "Clear.", "Essential."]},
        },
    },
    "person_level_below": 0.5,
    "person_level_terms": ["public use", "line list", "microdata"],
    "currency": {"recent_days": 90, "stale_days": 365},
}  # fmt: skip


@pytest.fixture(scope="module")
def config(tmp_path_factory: pytest.TempPathFactory) -> Config:
    return discovery.load_config(_write_config(tmp_path_factory.mktemp("config")))


def _result(
    i: str, name: str = "", updated: str = "2026-12-01T00:00:00.000Z", **extra: Any
) -> dict[str, Any]:
    resource = {
        "id": i,
        "name": name or f"Dataset {i}",
        "description": extra.get("description", "About it."),
        "columns_name": extra.get("columns", ["state", "year", "cases"]),
        "data_updated_at": updated,
        "updatedAt": "2026-12-16T00:00:00.000Z",  # a metadata edit: never read as the data's date
        "columns_field_name": extra.get("fields", ["state", "year", "cases"]),
        "type": extra.get("type", "dataset"),
        "provenance": extra.get("provenance", "official"),
    }
    return {
        "resource": resource,
        "classification": {
            "domain_category": "Surveillance",
            "domain_metadata": [
                {"key": "Common-Core_Update-Frequency", "value": extra.get("frequency", "Weekly")}
            ],
        },
        "metadata": {"license": "Public Domain", "domain": extra.get("domain", "data.cdc.gov")},
        "link": f"https://data.cdc.gov/d/{i}",
    }


def _listing(results: list[dict[str, Any]], page_size: int) -> Any:
    def get(url: str) -> bytes:
        offset = int(url.split("offset=")[1].split("&")[0])
        return json.dumps(
            {"results": results[offset : offset + page_size], "resultSetSize": len(results)}
        ).encode()

    return get


def _answers(**over: Any) -> dict[str, Any]:
    a = {
        "infectious": {"noul": 0.9},
        "role": {"choice": "surveillance", "confidence": 0.8},
        "population_level": {"noul": 0.95},
        "suppression": {"noul": 0.1},
        "usefulness": {"score": 3.2},
    }
    return {"answers": a | over, "usage": {"total_tokens": 700}}


class FakeScreen:
    def __init__(self, replies: list[Any] | None = None) -> None:
        self.replies = replies or []
        self.calls: list[tuple[str, bytes, Mapping[str, str]]] = []

    def __call__(self, url: str, body: bytes, headers: Mapping[str, str]) -> bytes:
        self.calls.append((url, body, headers))
        reply = self.replies.pop(0) if self.replies else _answers()
        if isinstance(reply, Exception):
            raise reply
        return json.dumps(reply).encode()


def _write_config(tmp_path: Path, **changes: Any) -> Path:
    doc = json.loads(json.dumps(SYNTHETIC))  # a deep copy
    for dotted, value in changes.items():
        *parents, last = dotted.split("__")
        node = doc
        for p in parents:
            node = node[p]
        if value is ...:
            del node[last]
        else:
            node[last] = value
    path = tmp_path / discovery.CONFIG_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(doc), encoding="utf-8")
    return tmp_path


# ---------------------------------------------------------------------------------------------------- config


def test_the_settings_file_loads() -> None:
    committed = discovery.load_config()  # the invented fixture (tests/conftest.py), never the real settings
    assert committed.portals and committed.screen_host in discovery.SCREEN_HOSTS
    assert "population_level" in {q.name for q in committed.questions}


def test_the_stored_columns(config: Config) -> None:
    assert config.catalog_url_for("data.cdc.gov").startswith("https://data.cdc.gov/")
    assert config.columns()[:3] == ["id", "domain", "name"] and "role_p" in config.columns()


@pytest.mark.parametrize(
    ("change", "said"),
    [
        ({"person_level_below": 0.49}, "floor fixed in code"),
        ({"person_level_below": 1}, "floor fixed in code"),
        ({"currency__recent_days": 400}, "fewer than"),
        ({"catalog_api__url": "http://{portal}/api/catalog/v1"}, "https URL"),
        ({"catalog_api__url": "https://api.us.socrata.com/api/catalog/v1"}, "own host"),
        ({"person_level_terms": []}, "person_level_terms"),
        ({"screen__max_wait_seconds": 0}, "whole number"),
        ({"screen__url": "https://user:pw@example.org/x"}, "https URL"),
        ({"screen__url": "https://generativelanguage.example.org/v1beta/decisions"}, "one host ADR 0025"),
        ({"screen__max_per_run": -1}, "whole number"),
        ({"screen__questions__population_level": ...}, "population_level"),
        ({"screen__questions__role__type": "guess"}, "type"),
        ({"screen__questions__usefulness__criteria": ["only one"]}, "two or more"),
        ({"screen__questions__infectious__criteria": {"a": "b"}}, "takes no criteria"),
        ({"surprise": 1}, "exactly"),
        ({"catalog_api__max_retries": 3}, "or neither"),
        ({"catalog_api__max_wait_seconds": 120}, "or neither"),
        (
            {"catalog_api__max_retries": 3, "catalog_api__max_wait_seconds": 120, "catalog_api__other": 1},
            "may have only",
        ),
        ({"catalog_api__max_retries": -1, "catalog_api__max_wait_seconds": 120}, "whole number"),
        ({"catalog_api__max_retries": 21, "catalog_api__max_wait_seconds": 120}, "whole number"),
        ({"catalog_api__max_retries": True, "catalog_api__max_wait_seconds": 120}, "whole number"),
        ({"catalog_api__max_retries": 3, "catalog_api__max_wait_seconds": 0}, "whole number"),
        ({"catalog_api__max_retries": 3, "catalog_api__max_wait_seconds": 3601}, "whole number"),
    ],
)
def test_a_config_it_cant_use_is_refused_with_the_reason(
    tmp_path: Path, change: dict[str, Any], said: str
) -> None:
    root = _write_config(tmp_path, **change)
    with pytest.raises(DiscoveryError, match=said):
        discovery.load_config(root)


@pytest.mark.parametrize(
    ("change", "said"),
    [
        ({"portals": ["data.example.com"]}, "government"),
        ({"screen__max_run_minutes": discovery.MAX_RUN_MINUTES + 1}, "max_run_minutes"),
    ],
)
def test_the_settings_can_never_loosen_a_fixed_limit(
    tmp_path: Path, change: dict[str, Any], said: str
) -> None:
    with pytest.raises(DiscoveryError, match=said):
        discovery.load_config(_write_config(tmp_path, **change))


@pytest.mark.parametrize(
    "changes",
    [
        {"portals": ["data.cdc.gov", "data.cdc.gov"]},
        {"portals": [f"p{n}.cdc.gov" for n in range(discovery.MAX_PORTALS + 1)]},
        {"catalog_api__url": "https://{portal}/sentinel-value"},
        {"catalog_api__url": "https://[{portal}/sentinel-value"},
        {"screen__url": "https://generativelanguage.googleapis.com:sentinel-value/x"},
        {"screen__url": "https://[sentinel-value"},
        {"screen__questions__role__type": ["sentinel-value"]},
        {"screen__questions__role__type": "sentinel-value"},
        {"screen__questions__population_level__instructions": "Is it sentinel-value?"},
        {"screen__questions__sentinel_value": {"type": "nope"}},
        {"person_level_terms": [["sentinel-value"]]},
        {"person_level_below": "sentinel-value"},
    ],
)
def test_a_bad_value_is_refused_without_being_printed(tmp_path: Path, changes: dict[str, Any]) -> None:
    folder = _write_config(tmp_path, **changes)
    with pytest.raises(DiscoveryError) as refused:
        discovery.load_config(folder)
    printed = "".join(traceback.format_exception(refused.value))
    assert "sentinel-value" not in printed and "sentinel_value" not in printed


def test_a_file_that_is_not_yaml_is_refused_without_its_text(tmp_path: Path) -> None:
    (tmp_path / discovery.CONFIG_PATH).write_text("portals: [sentinel-value", encoding="utf-8")
    with pytest.raises(DiscoveryError) as refused:
        discovery.load_config(tmp_path)
    assert "sentinel" not in "".join(traceback.format_exception(refused.value))


def test_the_settings_can_only_add_to_the_person_level_terms(tmp_path: Path) -> None:
    config = discovery.load_config(_write_config(tmp_path, person_level_terms=["Roster"]))
    assert set(config.person_level_terms) == {*discovery.PERSON_LEVEL_TERMS, "roster"}
    stricter = discovery.load_config(_write_config(tmp_path, person_level_below=0.9))
    assert stricter.person_level_below == 0.9


def test_the_listing_stops_at_the_runs_deadline_before_a_page(config: Config) -> None:
    results = [_result(f"dddd-{n:04d}") for n in range(3)]
    ticks = iter([0.0, 100.0])
    listed, cut = discovery.list_portal(
        "data.cdc.gov", replace(config, page_size=1), get=_listing(results, 1), clock=lambda: next(ticks),
        deadline=50.0,
    )  # fmt: skip
    assert [c.id for c in listed] == ["dddd-0000"] and cut
    with pytest.raises(DiscoveryError, match="before this listing began"):
        discovery.list_portal(
            "data.cdc.gov", config, get=_listing(results, 1), clock=lambda: 51.0, deadline=50.0
        )


def test_a_listing_cut_by_time_keeps_the_unread_rows_and_names_no_portal(config: Config) -> None:
    end = config.max_run_minutes * 60.0
    ticks = iter([0.0, 0.0, end + 1, end + 1])
    previous = {("data.cdc.gov", "dddd-0002"): {"id": "dddd-0002", "domain": "data.cdc.gov"}}
    _, rows, report = discovery.run(
        replace(config, page_size=1, portals=("data.cdc.gov", "data.example.gov")), set(), previous, None,
        get=_listing([_result("dddd-0000"), _result("dddd-0001")], 1), clock=lambda: next(ticks, end + 1),
        sleep=lambda _s: None, now=NOW,
    )  # fmt: skip
    assert [r["id"] for r in rows] == ["dddd-0000", "dddd-0002"]
    notes = " ".join(report.public_notes)
    assert "portal 1 of 2 was cut short" in notes and "portal 2 of 2 failed" in notes
    assert ".gov" not in notes


def test_a_refused_listing_is_named_by_position_in_the_public_notes(config: Config) -> None:
    def refused(url: str) -> bytes:
        raise fetch.FetchRefused("http_error", f"{url} answered 500", status=500)

    _, _, report = discovery.run(config, set(), {}, None, get=refused, now=NOW)
    assert list(report.listings_failed) == ["data.cdc.gov"]  # kept, in the private run.json
    assert ".gov" not in " ".join(report.public_notes)
    assert "portal 1 of 1 failed (the catalog refused" in " ".join(report.public_notes)


def test_one_pace_per_host_serves_the_whole_run(monkeypatch: pytest.MonkeyPatch, config: Config) -> None:
    paces: list[Any] = []

    def get(host: str, pace: Any) -> Any:
        paces.append(pace)
        return _listing([], 1)

    monkeypatch.setattr(discovery, "_get", get)
    discovery.run(replace(config, portals=("data.cdc.gov", "data.example.gov")), set(), {}, None, now=NOW)
    assert len(paces) == 2 and paces[0] is paces[1]


def test_the_discover_command_says_a_settings_failure_apart(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from health_data_registry import cli, private_settings

    monkeypatch.setenv(private_settings.DIR_ENV, str(_write_config(tmp_path, person_level_below=0.1)))
    assert cli.main(["discover", "--out", str(tmp_path / "run")]) == private_settings.SETTINGS_FAILED
    assert "floor fixed in code" in capsys.readouterr().err


def test_a_government_host_is_asked_at_most_every_ten_seconds() -> None:
    assert discovery.GOVERNMENT_PACE_S >= 10.0


# --------------------------------------------------------------------------------------------------- listing


def test_the_listing_reads_every_page_with_the_publishers_metadata(config: Config) -> None:
    results = [_result(f"aaaa-{i:04d}") for i in range(250)]
    found, cut = discovery.list_portal(
        "data.cdc.gov", config, get=_listing(results, config.page_size), deadline=None
    )
    assert len(found) == 250 and not cut
    c = found[0]
    assert (c.domain, c.name, c.columns, c.category, c.license) == (
        "data.cdc.gov", "Dataset aaaa-0000", ("state", "year", "cases"), "Surveillance", "Public Domain"
    )  # fmt: skip


def test_only_the_portals_own_official_datasets_are_kept(config: Config) -> None:
    results = [
        _result("llll-0001"),
        _result("llll-0002", domain="data.example.gov"),
        _result("llll-0003", provenance="community"),
        _result("llll-0004", type="chart"),
    ]
    urls: list[str] = []

    def get(url: str) -> bytes:
        urls.append(url)
        return _listing(results, config.page_size)(url)

    found, _ = discovery.list_portal("data.cdc.gov", config, get=get, deadline=None)
    assert [c.id for c in found] == ["llll-0001"]
    assert urls[0].startswith("https://data.cdc.gov/api/catalog/v1?") and "provenance=official" in urls[0]
    assert found[0].updated == "2026-12-01T00:00:00.000Z"  # data_updated_at, not updatedAt


def test_a_listing_that_reaches_max_pages_says_it_was_cut(config: Config) -> None:
    small = Config(**{**config.__dict__, "max_pages": 2})
    results = [_result(f"bbbb-{i:04d}") for i in range(5 * config.page_size)]
    found, cut = discovery.list_portal(
        "data.cdc.gov", small, get=_listing(results, config.page_size), deadline=None
    )
    assert cut and len(found) == 2 * config.page_size


def test_a_listing_that_is_not_json_stops_the_run(config: Config) -> None:
    with pytest.raises(DiscoveryError, match="not JSON"):
        discovery.list_portal("data.cdc.gov", config, get=lambda _url: b"<html>", deadline=None)


# A busy catalog page is retried only when the config names catalog_api.max_retries and max_wait_seconds (#946).
RETRYING = {"catalog_api__max_retries": 3, "catalog_api__max_wait_seconds": 120}


@pytest.fixture(scope="module")
def retrying(tmp_path_factory: pytest.TempPathFactory) -> Config:
    return discovery.load_config(_write_config(tmp_path_factory.mktemp("retrying"), **RETRYING))


def _busy_then(
    replies: list[Exception], results: list[dict[str, Any]], page_size: int
) -> tuple[Any, list[str]]:
    """A getter whose first calls raise the given errors and whose later calls list the results."""
    listing = _listing(results, page_size)
    urls: list[str] = []

    def get(url: str) -> bytes:
        urls.append(url)
        if replies:
            raise replies.pop(0)
        return listing(url)

    return get, urls


def _busy(status: int = 429, retry_after: float | None = 7.0) -> fetch.FetchRefused:
    return fetch.FetchRefused("http_error", "busy", status=status, retry_after=retry_after)


def test_the_retry_keys_are_read_together_or_not_at_all(config: Config, retrying: Config) -> None:
    assert (config.listing_retries, config.listing_max_wait_seconds) == (None, None)
    assert (retrying.listing_retries, retrying.listing_max_wait_seconds) == (3, 120)
    assert retrying.screen_version == config.screen_version  # the listing's retries shape no answer


def test_without_the_retry_keys_a_busy_page_fails_the_listing_at_once(config: Config) -> None:
    waits: list[float] = []
    get, urls = _busy_then([_busy()], [_result("rrrr-0001")], config.page_size)
    with pytest.raises(fetch.FetchRefused):
        discovery.list_portal("data.cdc.gov", config, get=get, sleep=waits.append, deadline=None)
    assert waits == [] and len(urls) == 1


@pytest.mark.parametrize("status", sorted(fetch.RETRY_AFTER_STATUSES))
def test_a_busy_page_is_asked_for_again_as_retry_after_asks(retrying: Config, status: int) -> None:
    waits: list[float] = []
    results = [_result(f"rrrr-{i:04d}") for i in range(150)]
    # The second page is busy twice, then answers.
    replies = [_busy(status, 7.0), _busy(status, 11.0)]
    listing = _listing(results, retrying.page_size)
    urls: list[str] = []

    def get(url: str) -> bytes:
        urls.append(url)
        if "offset=100" in url and replies:
            raise replies.pop(0)
        return listing(url)

    found, cut = discovery.list_portal("data.cdc.gov", retrying, get=get, sleep=waits.append, deadline=None)
    assert len(found) == 150 and not cut
    assert waits == [7.0, 11.0] and len(urls) == 4 and urls[1] == urls[2] == urls[3]


def test_a_busy_page_without_retry_after_waits_as_the_screen_does(retrying: Config) -> None:
    waits: list[float] = []
    get, _ = _busy_then([_busy(503, None), _busy(503, None)], [_result("rrrr-0001")], retrying.page_size)
    found, _ = discovery.list_portal("data.cdc.gov", retrying, get=get, sleep=waits.append, deadline=None)
    assert [c.id for c in found] == ["rrrr-0001"] and waits == [5.0, 10.0]


def test_each_page_has_its_own_retries(retrying: Config) -> None:
    assert retrying.listing_retries is not None
    results = [_result(f"rrrr-{i:04d}") for i in range(250)]
    listing = _listing(results, retrying.page_size)
    busy_left = {0: retrying.listing_retries, 100: retrying.listing_retries, 200: retrying.listing_retries}
    waits: list[float] = []

    def get(url: str) -> bytes:
        offset = int(url.split("offset=")[1].split("&")[0])
        if busy_left[offset]:
            busy_left[offset] -= 1
            raise _busy(retry_after=1.0)
        return listing(url)

    found, _ = discovery.list_portal("data.cdc.gov", retrying, get=get, sleep=waits.append, deadline=None)
    assert len(found) == 250 and len(waits) == 3 * retrying.listing_retries


def test_a_page_still_busy_after_every_retry_fails_the_listing(retrying: Config) -> None:
    assert retrying.listing_retries is not None
    waits: list[float] = []
    get, urls = _busy_then(
        [_busy(retry_after=1.0) for _ in range(retrying.listing_retries + 1)],
        [_result("rrrr-0001")],
        retrying.page_size,
    )
    with pytest.raises(
        DiscoveryError, match=r"page 1 of the catalog listing was still busy \(status 429\) after 3 retries"
    ):
        discovery.list_portal("data.cdc.gov", retrying, get=get, sleep=waits.append, deadline=None)
    assert len(waits) == retrying.listing_retries and len(urls) == retrying.listing_retries + 1


def test_a_page_that_asks_too_long_a_wait_fails_the_listing(retrying: Config) -> None:
    assert retrying.listing_max_wait_seconds is not None
    waits: list[float] = []
    get, urls = _busy_then(
        [_busy(retry_after=retrying.listing_max_wait_seconds + 1.0)],
        [_result("rrrr-0001")],
        retrying.page_size,
    )
    with pytest.raises(
        DiscoveryError, match=r"asked to wait 121 s, longer than catalog_api.max_wait_seconds \(120\)"
    ):
        discovery.list_portal("data.cdc.gov", retrying, get=get, sleep=waits.append, deadline=None)
    assert waits == [] and len(urls) == 1
    # The longest wait itself is allowed.
    get, _ = _busy_then(
        [_busy(retry_after=float(retrying.listing_max_wait_seconds))],
        [_result("rrrr-0001")],
        retrying.page_size,
    )
    discovery.list_portal("data.cdc.gov", retrying, get=get, sleep=waits.append, deadline=None)
    assert waits == [120.0]


def test_the_listings_refusals_name_the_limit_reached(tmp_path: Path) -> None:
    once = discovery.load_config(_write_config(tmp_path, **(RETRYING | {"catalog_api__max_retries": 1})))
    get, _ = _busy_then(
        [_busy(retry_after=1.0), _busy(retry_after=1.0)], [_result("rrrr-0001")], once.page_size
    )
    with pytest.raises(DiscoveryError, match=r"after 1 retry \(catalog_api\.max_retries\)"):
        discovery.list_portal("data.cdc.gov", once, get=get, sleep=lambda _s: None, deadline=None)
    # A wait just over the limit is printed as asked, never rounded down to the limit itself.
    get, _ = _busy_then([_busy(retry_after=120.4)], [_result("rrrr-0001")], once.page_size)
    with pytest.raises(DiscoveryError, match=r"asked to wait 120\.4 s, longer than"):
        discovery.list_portal("data.cdc.gov", once, get=get, sleep=lambda _s: None, deadline=None)


def test_a_listing_wait_never_runs_past_the_runs_deadline(retrying: Config) -> None:
    waits: list[float] = []
    get, _ = _busy_then([_busy(retry_after=60.0)], [_result("rrrr-0001")], retrying.page_size)
    with pytest.raises(DiscoveryError, match="waiting 60 s would pass the run's"):
        discovery.list_portal(
            "data.cdc.gov", retrying, get=get, sleep=waits.append, clock=lambda: 100.0, deadline=130.0
        )
    assert waits == []
    get, _ = _busy_then([_busy(retry_after=30.0)], [_result("rrrr-0001")], retrying.page_size)
    discovery.list_portal(
        "data.cdc.gov", retrying, get=get, sleep=waits.append, clock=lambda: 100.0, deadline=130.0
    )
    assert waits == [30.0]  # a wait that ends at the deadline is allowed


def test_other_refusals_are_never_retried(retrying: Config) -> None:
    waits: list[float] = []
    get, urls = _busy_then([_busy(status=500)], [_result("rrrr-0001")], retrying.page_size)
    with pytest.raises(fetch.FetchRefused):
        discovery.list_portal("data.cdc.gov", retrying, get=get, sleep=waits.append, deadline=None)
    assert waits == [] and len(urls) == 1


def test_the_run_retries_a_busy_listing_within_its_deadline(retrying: Config) -> None:
    get, _ = _busy_then([_busy(retry_after=9.0)], [_result("rrrr-0001")], retrying.page_size)
    waits: list[float] = []
    _, rows, report = discovery.run(
        retrying, set(), {}, KEY, get=get, post=FakeScreen(), sleep=waits.append, now=NOW, clock=lambda: 0.0
    )
    assert waits == [9.0] and report.listings_failed == {} and report.portals == {"data.cdc.gov": 1}
    assert report.listing_wait_seconds == 9.0  # the run records the time its listings spent waiting
    # The run's deadline (max_run_minutes from its start) also bounds the listing's waits.
    late = iter([0.0, *[retrying.max_run_minutes * 60.0] * 10])
    get, _ = _busy_then([_busy(retry_after=9.0)], [_result("rrrr-0001")], retrying.page_size)
    _, _, stopped = discovery.run(
        retrying,
        set(),
        {},
        KEY,
        get=get,
        post=FakeScreen(),
        sleep=waits.append,
        now=NOW,
        clock=lambda: next(late),
    )
    assert "minutes" in stopped.listings_failed["data.cdc.gov"] and waits == [9.0]


def test_the_registrys_own_sources_are_marked_known() -> None:
    from health_data_registry.registry import load_registry

    known = discovery.known_ids(ds.entry for ds in load_registry(ROOT))
    assert ("data.cdc.gov", "x9gk-5huc") in known  # NNDSS weekly


# ---------------------------------------------------------------------------------------------------- screen


def _candidate(i: str = "cccc-0001", **over: Any) -> Candidate:
    base = {"domain": "data.cdc.gov", "id": i, "name": "Weekly flu", "description": "Counts by state.",
            "columns": ("state", "week", "cases"), "updated": "2026-12-01T00:00:00.000Z", "category": "Flu",
            "license": "Public Domain", "link": f"https://data.cdc.gov/d/{i}"}  # fmt: skip
    return Candidate(**(base | over))


def test_the_screen_gets_the_metadata_and_the_key_in_its_header_only(config: Config) -> None:
    screen = FakeScreen()
    answers, tokens, cut = discovery.screen_one(_candidate(), config, KEY, post=screen)
    assert not cut
    assert answers == {"infectious": 0.9, "role": "surveillance", "role_p": 0.8, "population_level": 0.95,
                       "suppression": 0.1, "usefulness": 3.2} and tokens == 700  # fmt: skip
    ((url, body, headers),) = screen.calls
    assert url == config.screen_url and headers == {discovery.KEY_HEADER: KEY}
    assert KEY.encode() not in body
    sent = json.loads(body)
    assert sent["model"] == config.model and "Title: Weekly flu" in sent["input"]
    assert set(sent["questions"]) == {q.name for q in config.questions}


def test_a_long_description_is_cut_to_fit_one_request(config: Config) -> None:
    body, cut = discovery.request_body(_candidate(description="x" * 50_000), config)
    assert len(body) <= fetch.MAX_POST_BODY and cut
    _, not_cut = discovery.request_body(_candidate(), config)
    assert not not_cut


def test_a_busy_screen_is_waited_for_as_it_asks(config: Config) -> None:
    waits: list[float] = []
    busy = fetch.FetchRefused("http_error", "busy", status=429, retry_after=7.0)
    answers, _, _ = discovery.screen_one(
        _candidate(), config, KEY, post=FakeScreen([busy]), sleep=waits.append
    )
    assert waits == [7.0] and answers["usefulness"] == 3.2


def test_a_screen_still_busy_after_every_retry_stops_screening(config: Config) -> None:
    """Out of quota, every dataset left would get the same 429: the run stops screening, never counts errors."""
    busy = [fetch.FetchRefused("http_error", "busy", status=429, retry_after=1.0)] * (config.max_retries + 1)
    waits: list[float] = []
    with pytest.raises(ScreenStopped, match="still busy"):
        discovery.screen_one(_candidate(), config, KEY, post=FakeScreen(list(busy)), sleep=waits.append)
    assert len(waits) == config.max_retries
    _, _, report = _run(config, [_result("bbbb-0001"), _result("bbbb-0002")], screen=FakeScreen(list(busy)))
    assert "still busy" in (report.screen_stopped or "") and report.screen_errors == 0
    assert report.not_screened == 2


def test_an_account_out_of_credit_stops_the_screen_after_one_request(config: Config) -> None:
    screen = FakeScreen([fetch.FetchRefused("http_error", "payment required", status=402)])
    _, _, report = _run(config, [_result("bbbb-0001"), _result("bbbb-0002")], screen=screen)
    assert "out of credit" in (report.screen_stopped or "") and report.screen_errors == 0
    assert report.not_screened == 2 and any("out of credit" in n for n in report.public_notes)


def test_a_wait_past_the_runs_deadline_stops_the_screen(config: Config) -> None:
    busy = fetch.FetchRefused("http_error", "busy", status=429, retry_after=60.0)
    waits: list[float] = []
    with pytest.raises(ScreenStopped, match="minutes"):
        discovery.screen_one(
            _candidate(), config, KEY, post=FakeScreen([busy]), sleep=waits.append, clock=lambda: 100.0,
            deadline=130.0,
        )  # fmt: skip
    assert waits == []


def test_the_stored_cut_mark_is_the_one_the_request_used(
    config: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A description under description_chars can still be cut to fit one POST: the row says it was cut."""
    monkeypatch.setattr(fetch, "MAX_POST_BODY", 1500)
    _, rows, _ = _run(config, [_result("cccc-0001", description="y" * 1200)])
    assert rows[0]["description_cut"] is True
    _, rows, _ = _run(config, [_result("cccc-0002")])
    assert rows[0]["description_cut"] is False


def test_a_refused_key_stops_the_screen(config: Config) -> None:
    with pytest.raises(ScreenStopped, match="refused the key"):
        discovery.screen_one(
            _candidate(), config, KEY, post=FakeScreen([fetch.FetchRefused("http_error", "no", status=403)])
        )


@pytest.mark.parametrize(
    "reply",
    [
        {"answers": {}},
        _answers(role={"choice": "astrology", "confidence": 0.5}),
        _answers(infectious={"noul": 1.4}),
        _answers(usefulness={"score": 9}),
        {"nothing": True},
    ],
)
def test_an_answer_of_the_wrong_shape_is_refused(config: Config, reply: dict[str, Any]) -> None:
    with pytest.raises(ScreenError):
        discovery.screen_one(_candidate(), config, KEY, post=FakeScreen([reply]))


# ------------------------------------------------------------------------------------------------------- run


def _run(config: Config, results: list[dict[str, Any]], *, previous: Any = None, key: str | None = KEY,
         known: set[tuple[str, str]] | None = None, screen: FakeScreen | None = None) -> Any:  # fmt: skip
    return discovery.run(
        config, known or set(), previous or {}, key, get=_listing(results, config.page_size),
        post=screen or FakeScreen(), sleep=lambda _s: None, now=NOW,
    )  # fmt: skip


def test_a_run_screens_only_what_is_new_or_changed(config: Config, tmp_path: Path) -> None:
    results = [_result("dddd-0001"), _result("dddd-0002"), _result("dddd-0003")]
    candidates, rows, report = _run(config, results, known={("data.cdc.gov", "dddd-0003")})
    assert report.screened == 2 and report.known == 1
    discovery.write_run(tmp_path / "first", config, candidates, rows, report)
    previous = discovery.read_previous(tmp_path / "first")
    changed = [
        _result("dddd-0001"),
        _result("dddd-0002", updated="2026-12-15T00:00:00.000Z"),
        _result("dddd-0003"),
    ]
    screen = FakeScreen()
    _, rows2, report2 = _run(
        config, changed, previous=previous, known={("data.cdc.gov", "dddd-0003")}, screen=screen
    )
    assert report2.kept_from_last_run == 1 and report2.screened == 1 and len(screen.calls) == 1
    by_id = {r["id"]: r for r in rows2}
    assert by_id["dddd-0001"]["usefulness"] == "3.2"  # kept, as stored
    assert by_id["dddd-0003"]["screen_note"].startswith("already in the registry's catalog")
    # A catalogued source is a reviewed entry, not assessed here: neither marked nor cleared.
    assert by_id["dddd-0003"]["possibly_person_level"] == ""


def test_a_portal_whose_listing_fails_keeps_its_last_rows_and_the_others_go_on(
    config: Config, tmp_path: Path
) -> None:
    two = Config(**{**config.__dict__, "portals": ("data.cdc.gov", "data.example.gov")})
    candidates, rows, report = _run(config, [_result("pppp-0001")])
    discovery.write_run(tmp_path, config, candidates, rows, report)
    listing = _listing([_result("pppp-0002", domain="data.example.gov")], config.page_size)

    def get(url: str) -> bytes:
        if "domains=data.cdc.gov" in url:
            raise fetch.FetchRefused("http_error", "busy", status=503)
        return listing(url)

    _, rows2, report2 = discovery.run(
        two, set(), discovery.read_previous(tmp_path), KEY, get=get, post=FakeScreen(), sleep=lambda _s: None,
        now=NOW,
    )  # fmt: skip
    assert set(report2.listings_failed) == {"data.cdc.gov"} and report2.portals == {"data.example.gov": 1}
    by_id = {r["id"]: r for r in rows2}
    assert by_id["pppp-0001"]["usefulness"] == "3.2"  # last week's row, kept as it was
    assert by_id["pppp-0002"]["usefulness"] == 3.2


def test_answers_to_other_questions_are_asked_again(config: Config, tmp_path: Path) -> None:
    candidates, rows, report = _run(config, [_result("eeee-0001")])
    discovery.write_run(tmp_path, config, candidates, rows, report)
    previous = discovery.read_previous(tmp_path)
    previous[("data.cdc.gov", "eeee-0001")]["screen_version"] = "older"
    _, _, again = _run(config, [_result("eeee-0001")], previous=previous)
    assert again.screened == 1 and again.kept_from_last_run == 0


def test_without_a_key_nothing_is_screened_and_the_run_says_so(config: Config) -> None:
    _, rows, report = _run(config, [_result("ffff-0001")], key=None)
    assert report.no_key and report.not_screened == 1 and report.screened == 0
    assert rows[0]["screen_note"] == "not screened yet (no key for the screen)"


def test_the_per_run_cap_leaves_the_rest_for_next_week(config: Config) -> None:
    capped = Config(**{**config.__dict__, "max_per_run": 1})
    _, rows, report = _run(capped, [_result("gggg-0001"), _result("gggg-0002")])
    assert report.screened == 1 and report.not_screened == 1
    assert any(r.get("screen_note") == "not screened yet (this run's cap reached)" for r in rows)


def test_a_stopped_screen_leaves_every_later_dataset_unscreened(config: Config) -> None:
    refused = fetch.FetchRefused("http_error", "no", status=401)
    _, _, report = _run(config, [_result(f"hhhh-000{i}") for i in range(3)], screen=FakeScreen([refused]))
    assert report.screen_stopped and report.not_screened == 3 and report.screened == 0


def test_a_run_that_reaches_its_minutes_stops_screening(config: Config) -> None:
    ticks = iter([0.0, 0.0, 0.0, config.max_run_minutes * 60 + 1.0, 1e9, 1e9])
    _, rows, report = discovery.run(
        config, set(), {}, KEY, get=_listing([_result("mmmm-0001"), _result("mmmm-0002")], config.page_size),
        post=FakeScreen(), sleep=lambda _s: None, now=NOW, clock=lambda: next(ticks),
    )  # fmt: skip
    assert report.screened == 1 and report.not_screened == 1 and "minutes" in (report.screen_stopped or "")


def test_a_wait_longer_than_the_config_allows_stops_the_screen(config: Config) -> None:
    long = fetch.FetchRefused("http_error", "busy", status=429, retry_after=config.max_wait_seconds + 1.0)
    with pytest.raises(ScreenStopped, match="wait"):
        discovery.screen_one(_candidate(), config, KEY, post=FakeScreen([long]), sleep=lambda _s: None)


def test_the_run_files(config: Config, tmp_path: Path) -> None:
    candidates, rows, report = _run(config, [_result("iiii-0001"), _result("iiii-0002")])
    discovery.write_run(tmp_path, config, candidates, rows, report)
    assert {p.name for p in tmp_path.iterdir()} == {
        "candidates.json",
        "scored.csv",
        "questions.json",
        "run.json",
    }
    header = (tmp_path / "scored.csv").read_text(encoding="utf-8").splitlines()[0].split(",")
    assert header == config.columns()
    assert json.loads((tmp_path / "questions.json").read_text())["model"] == config.model
    assert json.loads((tmp_path / "run.json").read_text())["screened"] == 2
    assert json.loads((tmp_path / "candidates.json").read_text())[0]["columns"] == ["state", "year", "cases"]
    assert KEY not in "".join(p.read_text(encoding="utf-8") for p in tmp_path.iterdir())


def test_a_title_a_spreadsheet_would_run_is_written_as_text(config: Config, tmp_path: Path) -> None:
    candidates, rows, report = _run(config, [_result("qqqq-0001", name='=HYPERLINK("x")')])
    discovery.write_run(tmp_path, config, candidates, rows, report)
    assert "'=HYPERLINK" in (tmp_path / "scored.csv").read_text(encoding="utf-8")
    assert json.loads((tmp_path / "candidates.json").read_text())[0]["name"] == '=HYPERLINK("x")'


def test_the_first_runs_files_without_a_screen_version_are_screened_again(
    config: Config, tmp_path: Path
) -> None:
    """The initial load (17 Dec 2026) has no screen_version column: its answers are asked again under this config."""
    (tmp_path / "scored.csv").write_text(
        "id,domain,name,usefulness,infectious,role,role_p,population_level,discontinued,updated,link\n"
        "jjjj-0001,data.cdc.gov,Old,3.5,0.99,surveillance,0.9,0.98,0.02,2026-12-01T00:00:00.000Z,https://x\n",
        encoding="utf-8",
    )
    _, _, report = _run(config, [_result("jjjj-0001")], previous=discovery.read_previous(tmp_path))
    assert report.screened == 1


# --------------------------------------------------------------------------------------- currency, person level


@pytest.mark.parametrize(
    ("updated", "status"),
    [
        ("2026-12-01T00:00:00.000Z", "recent"),
        ("2026-06-01T00:00:00.000Z", "past_year"),
        ("2019-01-02T21:50:57.000Z", "stale"),
        ("", "unknown"),
    ],
)
def test_currency_comes_from_the_publishers_date(config: Config, updated: str, status: str) -> None:
    got, words = discovery.currency(updated, date(2026, 12, 17), config)
    assert got == status and words


@pytest.mark.parametrize(
    ("value", "version", "person_level"),
    [("0.95", "current", False), ("0.2", "current", True), ("", "current", True), ("nan", "current", True),
     (None, "current", True), ("0.95", "older", True)],
)  # fmt: skip
def test_person_level_fails_closed(config: Config, value: Any, version: str, person_level: bool) -> None:
    row: dict[str, Any] = {"screen_version": config.screen_version if version == "current" else "older"}
    if value is not None:
        row["population_level"] = value
    assert discovery.possibly_person_level(row, config) is person_level


def test_the_publishers_own_words_mark_a_dataset_whatever_the_screen_says(config: Config) -> None:
    row = {"screen_version": config.screen_version, "population_level": "0.99"}
    public_use = _candidate(name="COVID-19 Case Surveillance Public Use Data")
    assert discovery.possibly_person_level(row, config, public_use)
    assert not discovery.possibly_person_level(row, config, _candidate())
    _, rows, _ = _run(config, [_result("nnnn-0001", name="Case Surveillance Public Use Data")])
    assert rows[0]["possibly_person_level"] is True


# --------------------------------------------------------------------------------------------------- command


def test_the_discover_command_writes_the_run(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from health_data_registry import cli

    monkeypatch.delenv(discovery.KEY_ENV, raising=False)
    config = discovery.load_config()
    monkeypatch.setattr(
        discovery, "_get", lambda _host, _pace: _listing([_result("kkkk-0001")], config.page_size)
    )
    assert cli.main(["discover", "--out", str(tmp_path / "run")]) == 0
    report = json.loads((tmp_path / "run" / "run.json").read_text())
    assert report["listed"] == len(config.portals) and report["no_key"] is True


# ---------------------------------------------------------------------------------------- overlap, frequency


def test_a_dataset_holding_a_sources_fields_is_marked_as_possibly_the_same_data(config: Config) -> None:
    fields = {
        "data.cdc.gov": {"cdc_example": frozenset({"state", "week", "cases"}), "other": frozenset({"x"})}
    }
    results = [
        _result("oooo-0001", fields=["state", "week", "cases", "deaths"]),
        _result("oooo-0002", fields=["state", "week"]),
    ]
    _, rows, _ = discovery.run(
        config, set(), {}, None, get=_listing(results, config.page_size), now=NOW, fields=fields
    )
    by = {r["id"]: r for r in rows}
    assert (
        by["oooo-0001"]["overlap_source"],
        by["oooo-0001"]["overlap_shared"],
        by["oooo-0001"]["overlap_of"],
    ) == ("cdc_example", 3, 3)
    assert "overlap_source" not in by["oooo-0002"]  # part of a source's fields is not the same data
    assert by["oooo-0001"]["stated_frequency"] == "Weekly"


def test_the_catalog_fields_come_from_each_contract() -> None:
    from health_data_registry.registry import load_registry

    fields = discovery.catalog_fields(load_registry(ROOT))
    assert "cdc_nndss_weekly" in fields["data.cdc.gov"] and fields["data.cdc.gov"]["cdc_nndss_weekly"]


# ---------------------------------------------------------------------------------------------------- workflow


def test_the_job_outlasts_the_runs_own_minutes() -> None:
    """GitHub kills a job at its timeout and the upload never runs: the run's own stop must come first, with room
    for setup, the listing, the last request and the upload."""
    wf = yaml.safe_load((ROOT / ".github" / "workflows" / "discovery.yml").read_text("utf-8"))
    timeout = wf["jobs"]["discover"]["timeout-minutes"]
    assert timeout >= discovery.MAX_RUN_MINUTES + 20


def test_the_job_reads_only_the_discovery_environments_own_secrets() -> None:
    """A repository or organization secret of the same name would be read where the environment has none."""
    text = (ROOT / ".github" / "workflows" / "discovery.yml").read_text("utf-8")
    assert "secrets.HF_TOKEN" not in text and "secrets.GEMINI_API_KEY" not in text
    assert "secrets.DISCOVERY_HF_TOKEN" in text and "secrets.DISCOVERY_SCREEN_KEY" in text
