"""The private store of mdhhs_sti_county (the maintainer's decision of 11 Dec 2026, #549): the batch fill, what it
stores, the pace it keeps, and how answers read the store.

Synthetic pages only (tests/mdhhs_sti_pages.py); every store is a temporary folder and nothing is fetched.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from health_data_registry import private, tools
from health_data_registry.private_fill import PersistedPace, fill, missing_places, parts
from health_data_registry.query import Engine
from health_data_registry.registry import Registry, load_registry
from tests.adapters.helpers import Site, fetch_of
from tests.mdhhs_sti_pages import site_pages

ROOT = Path(__file__).resolve().parents[1]
DS = "mdhhs_sti_county"
HELD = [
    "s-0",
    "c-42",
    "c-82",
]  # the places the synthetic site serves, in catalog order: Michigan, Keweenaw, Wayne


@pytest.fixture(scope="module")
def reg() -> Registry:
    return load_registry(ROOT)


class Clock:
    """A clock that moves only when the fill sleeps, so a test never waits."""

    def __init__(self) -> None:
        self.now = 1_000_000.0
        self.slept: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += seconds


def _fill(reg: Registry, lake: Path, site: Any, only: list[str] = HELD) -> Any:
    clock = Clock()
    got = fill(lake, reg.get(DS), site, only=only, hold_host=False, clock=clock, sleep=clock.sleep)
    return got, clock


def test_one_partition_per_declared_place_in_catalog_order(reg: Registry) -> None:
    got = parts(reg.get(DS))
    assert len(got) == 84  # Michigan and its 83 counties
    assert [p.name for p in got[:3]] == ["s-0", "c-1", "c-2"]
    wayne = next(p for p in got if p.name == "c-82")
    assert wayne.place == "Wayne County, Michigan"
    assert wayne.scope == {"area_type": frozenset({"C"}), "area_code": frozenset({"82"})}


def test_the_fill_stores_each_place_as_read_with_its_pages(reg: Registry, tmp_path: Path) -> None:
    site = Site(site_pages())
    summary, clock = _fill(reg, tmp_path, site)
    assert summary.written == HELD and summary.failed is None
    assert len(site.calls) == 6  # each place's case and rate pages, nothing else
    folder = private.area(tmp_path, DS)
    wayne = [json.loads(x) for x in (folder / "c-82.jsonl").read_text(encoding="utf-8").splitlines()]
    assert {r["area_name"] for r in wayne} == {"Wayne County, Michigan"}
    assert all(isinstance(v, str) or v is None for r in wayne for v in r.values())  # as sent: text or null
    manifest = private.read_manifest(folder, "c-82")
    assert manifest is not None and manifest["complete"] is True
    assert sorted(p["url"] for p in manifest["pages"]) == sorted(u for u in site.calls if "AreaCode=82&" in u)
    # The raw pages are kept owner-only beside the store, never in the shared lake.
    raw = folder / private.RAW_DIR
    assert {p["sha256"] for p in manifest["pages"]} <= {f.name for f in raw.iterdir()}
    assert oct(folder.stat().st_mode & 0o777) == "0o700" and not (tmp_path / "raw").exists()


def test_the_fill_keeps_ten_seconds_between_requests_and_saves_the_time_first(
    reg: Registry, tmp_path: Path
) -> None:
    site = Site(site_pages())
    _summary, clock = _fill(reg, tmp_path, site)
    assert clock.slept == [10.0] * 5  # six requests, each 10 s after the one before
    saved = json.loads(
        (tmp_path / "crawl_state/pace/vitalstats.michigan.gov.json").read_text(encoding="utf-8")
    )
    assert saved["pace_s"] == 10.0


def test_a_restarted_fill_keeps_the_pace_from_the_saved_time(tmp_path: Path) -> None:
    clock = Clock()
    sent: list[float] = []

    def get(url: str) -> Any:
        sent.append(clock.now)
        return fetch_of(url, b"x")

    url = "https://vitalstats.michigan.gov/osr/std/STDMasterTrends.asp"
    PersistedPace(get, tmp_path, 10.0, clock=clock, sleep=clock.sleep)(url)
    clock.now += 3  # a new process three seconds later
    PersistedPace(get, tmp_path, 10.0, clock=clock, sleep=clock.sleep)(url)
    assert sent[1] - sent[0] == 10.0


def test_a_fill_that_stops_keeps_the_places_it_finished(reg: Registry, tmp_path: Path) -> None:
    pages = site_pages()
    broken = next(u for u in pages if "AreaCode=82&" in u)
    site = Site({**pages, broken: ConnectionError("MDHHS did not answer")})
    summary, _clock = _fill(reg, tmp_path, site)
    assert summary.written == ["s-0", "c-42"] and summary.failed == "c-82"
    assert "did not answer" in str(summary.reason)
    stored = sorted(p.name for p in private.area(tmp_path, DS).glob("*.jsonl"))
    assert stored == ["c-42.jsonl", "s-0.jsonl"]  # Wayne, where it stopped, left nothing half-written


def test_an_unknown_partition_is_refused_before_any_request(reg: Registry, tmp_path: Path) -> None:
    site = Site(site_pages())
    with pytest.raises(ValueError, match="no partition c-99"):
        _fill(reg, tmp_path, site, only=["c-99"])
    assert site.calls == []


@pytest.mark.parametrize(
    ("record", "code"),
    [
        ({"Gender": "Total", "poster_pdf": "x"}, "undeclared_field"),
        ({"Gender": "Total", "2001": 12.0}, "not_as_sent"),
    ],
)
def test_the_store_keeps_only_the_fields_the_source_reads_as_text(
    reg: Registry, tmp_path: Path, record: dict[str, Any], code: str
) -> None:
    with pytest.raises(private.PrivateRefused) as e:
        private.write_records(tmp_path, reg.get(DS), "s-0", [record], [fetch_of("https://x/y", b"x")])
    assert e.value.code == code
    assert not private.area(tmp_path, DS).exists() or not any(private.area(tmp_path, DS).glob("*.jsonl"))


def test_a_store_of_records_is_never_written_by_contract_column(reg: Registry, tmp_path: Path) -> None:
    with pytest.raises(private.PrivateRefused) as e:
        private.write_rows(tmp_path, reg.get(DS), "s-0", [{"place": "Michigan"}])
    assert e.value.code == "records_only"


def test_answers_name_the_places_the_store_does_not_hold_yet(reg: Registry, tmp_path: Path) -> None:
    _fill(reg, tmp_path, Site(site_pages()))
    eng = Engine(registry=reg, lake=tmp_path, hub=None, fetch_at_run_time=False)
    m = eng.manifest(DS)
    assert m.origin == "private" and m.partial
    assert m.source_urls and all("vitalstats.michigan.gov" in u for u in m.source_urls)
    assert len(m.raw_sha256) == len(m.source_urls) == 6
    assert any("doesn't hold every place yet" in n and "Alcona County, Michigan" in n for n in m.notes)
    assert any("michigan.gov/som/footer/policies" in n for n in m.notes)  # the terms on every answer
    assert len(missing_places(reg.get(DS), HELD)) == 81


def test_wayne_beside_michigan_reads_from_the_store_with_the_terms(reg: Registry, tmp_path: Path) -> None:
    _fill(reg, tmp_path, Site(site_pages()))
    eng = Engine(registry=reg, lake=tmp_path, hub=None, fetch_at_run_time=False)
    out = tools.get_series(
        reg, eng, condition="Chlamydia", locations=["Wayne County, Michigan", "Michigan"],
        year_start=2023, year_end=2024, source_id=DS, fmt="json",
    )  # fmt: skip
    assert isinstance(out, dict) and out.get("rows"), out
    rows = [dict(zip(out["columns"], r, strict=True)) for r in out["rows"]]
    assert {r["location"] for r in rows} == {"Wayne County, Michigan", "Michigan"}
    assert "michigan.gov/som/footer/policies" in json.dumps(out)


def test_a_store_out_of_reach_says_so_and_points_to_mdhhs(
    reg: Registry, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(private.HF_TOKEN_ENV, raising=False)
    eng = Engine(registry=reg, lake=tmp_path, hub=None, fetch_at_run_time=False)
    out = tools.get_series(
        reg, eng, condition="Chlamydia", locations=["Wayne County, Michigan"], source_id=DS, fmt="json"
    )
    text = json.dumps(out)
    assert "private store" in text and "https://www.michigan.gov/HIVSTI" in text
    assert "abstract" not in text.lower() and "pubmed" not in text.lower()
    assert "Traceback" not in text


def test_an_ohio_question_never_reaches_the_store(reg: Registry) -> None:
    why = tools.not_read_live(reg.get(DS), ["Ohio"])
    assert why is not None and "covers Michigan only" in why


# ------------------------------------------------------------------------------------------------ live fallback


def _hosted_like(reg: Registry, lake: Path, site: Any) -> Engine:
    """An engine that may read publishers at run time, as the hosted server does."""
    return Engine(registry=reg, lake=lake, hub=None, fetch_at_run_time=True, getter=site)


def _series(reg: Registry, eng: Engine, places: list[str]) -> Any:
    return tools.get_series(
        reg,
        eng,
        condition="Chlamydia",
        locations=places,
        year_start=2024,
        year_end=2024,
        source_id=DS,
        fmt="json",
    )


def test_places_the_store_holds_are_answered_without_reading_mdhhs(reg: Registry, tmp_path: Path) -> None:
    _fill(reg, tmp_path, Site(site_pages()))
    site = Site(site_pages())
    out = _series(reg, _hosted_like(reg, tmp_path, site), ["Wayne County, Michigan", "Michigan"])
    assert isinstance(out, dict) and out.get("rows"), out
    assert site.calls == []  # the batch fill is the only reader of michigan.gov for these places
    assert "so this answer read" not in json.dumps(out)


def test_a_place_the_store_lacks_is_read_live_and_the_answer_says_so(reg: Registry, tmp_path: Path) -> None:
    _fill(reg, tmp_path, Site(site_pages()), only=["s-0", "c-42"])  # no Wayne yet
    site = Site(site_pages())
    eng = _hosted_like(reg, tmp_path, site)
    out = _series(reg, eng, ["Wayne County, Michigan", "Michigan"])
    assert isinstance(out, dict) and out.get("rows"), out
    rows = [dict(zip(out["columns"], r, strict=True)) for r in out["rows"]]
    assert {r["location"] for r in rows} == {"Wayne County, Michigan", "Michigan"}
    assert len(site.calls) == 4  # Wayne's and Michigan's case and rate pages, nothing else
    text = json.dumps(out)
    assert "doesn't hold Wayne County, Michigan yet" in text and "kept nothing" in text
    assert sorted(p.name for p in private.area(tmp_path, DS).glob("*.jsonl")) == ["c-42.jsonl", "s-0.jsonl"]
    # The next question about places the store holds answers from the store again, reading nothing more.
    out = _series(reg, eng, ["Keweenaw County, Michigan", "Michigan"])
    assert isinstance(out, dict) and out.get("rows"), out
    assert len(site.calls) == 4 and "so this answer read" not in json.dumps(out)


def test_a_store_out_of_reach_is_read_live_for_the_places_asked(
    reg: Registry, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(private.HF_TOKEN_ENV, raising=False)
    site = Site(site_pages())
    out = _series(reg, _hosted_like(reg, tmp_path, site), ["Wayne County, Michigan"])
    assert isinstance(out, dict) and out.get("rows"), out
    assert len(site.calls) == 4
    assert "couldn't be reached" in json.dumps(out)
    assert not private.area(tmp_path, DS).exists()  # a live read stores nothing


def test_a_store_out_of_reach_and_no_place_named_is_refused_in_plain_words(
    reg: Registry, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(private.HF_TOKEN_ENV, raising=False)
    site = Site(site_pages())
    out = tools.get_provenance(reg, _hosted_like(reg, tmp_path, site), source_id=DS, fmt="json")
    text = json.dumps(out)
    assert "private store" in text and "https://www.michigan.gov/HIVSTI" in text
    assert site.calls == []
