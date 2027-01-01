"""The private store of mdhhs_sti_county (the maintainer's decision of 11 Dec 2026, #549): the batch fill, what it
stores, the pace it keeps, and how answers read the store.

Synthetic pages only (tests/mdhhs_sti_pages.py); every store is a temporary folder and nothing is fetched.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import pytest

from health_data_registry import checkpoint, private, tools
from health_data_registry.private_fill import PersistedPace, fill, missing_places, parts
from health_data_registry.query import Engine
from health_data_registry.registry import Registry, load_registry
from tests.adapters.helpers import Site, fetch_of
from tests.mdhhs_sti_pages import page, site_pages, url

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


def _fill(reg: Registry, lake: Path, site: Any, only: list[str] = HELD, clock: Clock | None = None) -> Any:
    clock = clock or Clock()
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


def test_a_page_not_as_described_is_named_and_the_next_place_is_read(reg: Registry, tmp_path: Path) -> None:
    pages = site_pages()
    changed = {u: b"<html><body>Moved</body></html>" for u in pages if "AreaCode=42&" in u}
    summary, _clock = _fill(reg, tmp_path, Site({**pages, **changed}))
    assert changed and list(summary.unread) == ["c-42"] and summary.failed is None
    assert "c-82" in summary.written and "c-42" not in summary.written  # Wayne comes after it
    assert not (private.area(tmp_path, DS) / "c-42.jsonl").exists()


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
    assert m.source_urls and {urlsplit(u).hostname for u in m.source_urls} == {"vitalstats.michigan.gov"}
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


# ------------------------------------------------------------------------------------------------ review round


def test_a_field_the_publisher_dropped_is_refused_when_read_from_the_store(
    reg: Registry, tmp_path: Path
) -> None:
    """The store keeps only the fields each record arrived with, so a dropped column fails the layout check on a
    stored read as it would on a live one, never served as blanks."""
    ds = reg.get(DS)
    _fill(reg, tmp_path, Site(site_pages()), only=["s-0"])
    path = private.area(tmp_path, DS) / "s-0.jsonl"
    rows = [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines()]
    assert all("Gender" in r for r in rows)
    for r in rows:
        del r["Gender"]
    page_url = f"{ds.entry.source.api_url}?AreaCode=0&AreaType=S&ActiveGender=T&Stat=N"
    private.write_records(tmp_path, ds, "s-0", rows, [fetch_of(page_url, b"x")])
    stored = [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines()]
    assert all("Gender" not in r for r in stored)  # absent, not a null the store made up
    out = _series(reg, Engine(registry=reg, lake=tmp_path, hub=None, fetch_at_run_time=False), ["Michigan"])
    assert not (isinstance(out, dict) and out.get("rows")), out


def test_a_fill_whose_pages_fail_their_checks_keeps_the_stored_copy(
    reg: Registry, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _summary, clock = _fill(reg, tmp_path, Site(site_pages()), only=["s-0"])
    before = (private.area(tmp_path, DS) / "s-0.jsonl").read_bytes()
    monkeypatch.setattr("health_data_registry.private_fill.checked", lambda *_a: "a check that did not run")
    summary, _clock = _fill(reg, tmp_path, Site(site_pages()), only=["s-0"], clock=clock)
    assert summary.failed == "s-0" and summary.reason == "a check that did not run" and summary.written == []
    assert (private.area(tmp_path, DS) / "s-0.jsonl").read_bytes() == before


def test_a_fill_on_stale_compiled_models_keeps_what_it_read_and_fails(
    reg: Registry, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """code-review on #1087: this install's fault never loses a read (hard rule 15), and the run says so."""
    from health_data_registry import live

    doc = json.loads(json.dumps(live.compiled_models_file()))
    doc["datasets"][DS]["contract_sha256"] = "0" * 64
    monkeypatch.setattr(live, "compiled_models_file", lambda: doc)
    summary, _clock = _fill(reg, tmp_path, Site(site_pages()))
    assert summary.written == HELD and summary.failed is None
    assert summary.stale is not None and "without its data checks" in summary.stale
    assert summary.warnings.count(summary.stale) == 1  # said once, however many places
    assert sorted(p.stem for p in private.area(tmp_path, DS).glob("*.jsonl")) == sorted(HELD)


def test_the_fill_checks_each_place_through_the_models_before_storing_it(
    reg: Registry, tmp_path: Path
) -> None:
    from health_data_registry.private_fill import checked

    ds = reg.get(DS)
    _fill(reg, tmp_path, Site(site_pages()), only=["s-0"])
    rows = [
        json.loads(x)
        for x in (private.area(tmp_path, DS) / "s-0.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    assert (
        checked(ds, rows, [fetch_of("https://vitalstats.michigan.gov/x", b"x")]) is None
    )  # MDHHS's layout passes
    with pytest.raises(ValueError):  # a column the publisher dropped: the staging refuses, nothing is stored
        checked(
            ds, [{k: v for k, v in r.items() if k != "Gender"} for r in rows], [fetch_of("https://x/y", b"x")]
        )


@pytest.mark.parametrize(
    ("change", "why"),
    [
        ({"contract_version": "0.0.1"}, "saved before the registry changed how it reads these tables"),
        ({"sha256": "0" * 64}, "don't match the manifest"),
        (
            {"store": "rows"},
            "stored as rows by contract column, while this source's store holds the publisher's",
        ),  # #768
    ],
)
def test_a_partition_not_as_its_manifest_says_is_not_held(
    reg: Registry, tmp_path: Path, change: dict[str, Any], why: str
) -> None:
    _fill(reg, tmp_path, Site(site_pages()))
    folder = private.area(tmp_path, DS)
    mpath = folder / f"c-82{private.MANIFEST_SUFFIX}"
    m = json.loads(mpath.read_text(encoding="utf-8"))
    mpath.write_text(json.dumps({**m, **change}), encoding="utf-8")
    eng = Engine(registry=reg, lake=tmp_path, hub=None, fetch_at_run_time=False)
    got = eng.manifest(DS)
    assert any("(Wayne County, Michigan) was not used" in n and why in n for n in got.notes)
    assert "Wayne County, Michigan" in missing_places(reg.get(DS), eng._private_parts[DS])


def test_a_place_the_catalog_no_longer_declares_is_not_read(reg: Registry, tmp_path: Path) -> None:
    _fill(reg, tmp_path, Site(site_pages()))
    folder = private.area(tmp_path, DS)
    for suffix in (".jsonl", private.MANIFEST_SUFFIX):
        (folder / f"c-82{suffix}").rename(folder / f"c-999{suffix}")
    got = Engine(registry=reg, lake=tmp_path, hub=None, fetch_at_run_time=False).manifest(DS)
    assert any("(c-999) was not used" in n for n in got.notes)


def test_places_read_at_different_times_say_so_and_cite_the_oldest(reg: Registry, tmp_path: Path) -> None:
    _fill(reg, tmp_path, Site(site_pages()))
    folder = private.area(tmp_path, DS)
    mpath = folder / f"c-82{private.MANIFEST_SUFFIX}"
    m = json.loads(mpath.read_text(encoding="utf-8"))
    m["pages"] = [{**p, "retrieved_at": "2026-11-17T09:20:00+00:00"} for p in m["pages"]]
    mpath.write_text(json.dumps(m), encoding="utf-8")
    got = Engine(registry=reg, lake=tmp_path, hub=None, fetch_at_run_time=False).manifest(DS)
    assert got.retrieved_at.startswith("2026-11-17")
    assert any("at different times, between 2026-11-17" in n for n in got.notes)


def test_after_a_fallback_read_a_question_the_store_answers_uses_the_store(
    reg: Registry, tmp_path: Path
) -> None:
    _fill(reg, tmp_path, Site(site_pages()), only=["s-0", "c-42"])  # no Wayne
    site = Site(site_pages())
    eng = _hosted_like(reg, tmp_path, site)
    _series(reg, eng, ["Wayne County, Michigan", "Michigan"])  # Wayne read live as a fallback
    assert len(site.calls) == 4
    m = eng.manifest(DS)  # a call naming no place: the store, not the two-place fallback read
    assert m.origin == "private" and not any("so this answer read" in n for n in m.notes)
    assert len(site.calls) == 4


def test_the_isolated_child_reads_the_store_as_the_hosted_server_does(reg: Registry, tmp_path: Path) -> None:
    from health_data_registry.isolation import Isolation

    _fill(reg, tmp_path, Site(site_pages()))
    eng = Engine(registry=reg, lake=tmp_path, hub=None, fetch_at_run_time=False, isolation=Isolation())
    out = _series(reg, eng, ["Wayne County, Michigan", "Michigan"])
    assert isinstance(out, dict) and out.get("rows"), out


def test_a_place_with_no_page_of_its_own_reads_only_the_comparison_place(
    reg: Registry, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every place set names an always place, so a question naming none of its places reads only that place's pages
    (Michigan's here) and says which places it has: never every page, never "names no place"."""
    monkeypatch.delenv(private.HF_TOKEN_ENV, raising=False)
    site = Site(site_pages())
    out = _series(reg, _hosted_like(reg, tmp_path, site), ["Detroit"])
    assert isinstance(out, dict) and {r[0] for r in out["rows"]} == {"Michigan"}, out
    assert "for Michigan, not the smaller place asked" in out["notes"][0]
    assert "names no place" not in json.dumps(out)
    assert len(site.calls) == 2 and all("AreaCode=0&AreaType=S" in u for u in site.calls)


def test_bulk_answers_from_the_store_carry_mdhhs_source_and_terms(reg: Registry, tmp_path: Path) -> None:
    """The maintainer's decision of 12 Dec 2026: no per-call limits on the private store, and every answer from it,
    query_sql and a get_series naming no place included, carries MDHHS as its source, its terms and its pages."""
    _fill(reg, tmp_path, Site(site_pages()))
    eng = Engine(registry=reg, lake=tmp_path, hub=None, fetch_at_run_time=False)
    answers = [
        tools.query_sql(eng, f"SELECT place, year, value FROM {DS}", fmt="json"),
        tools.get_series(reg, eng, condition="Chlamydia", source_id=DS, fmt="json"),
    ]
    for out in answers:
        assert isinstance(out, dict) and out.get("rows"), out
        text = json.dumps(out)
        assert "Michigan Department of Health and Human Services" in text
        assert "https://www.michigan.gov/som/footer/policies" in text  # the terms
        assert "https://vitalstats.michigan.gov/osr/std/STDMasterTrends.asp" in text  # the pages it came from


def test_a_store_of_records_records_its_kind_and_leaves_out_an_old_rows_partition(
    reg: Registry, tmp_path: Path
) -> None:
    _fill(reg, tmp_path, Site(site_pages()))
    folder = private.area(tmp_path, DS)
    mpath = folder / f"c-82{private.MANIFEST_SUFFIX}"
    m = json.loads(mpath.read_text(encoding="utf-8"))
    assert m["store"] == "records"
    # A manifest from before writers recorded their kind, written by write_rows: no store, no pages.
    old = {k: v for k, v in m.items() if k not in ("store", "pages")}
    mpath.write_text(json.dumps(old), encoding="utf-8")
    got = Engine(registry=reg, lake=tmp_path, hub=None, fetch_at_run_time=False).manifest(DS)
    assert any(
        "(Wayne County, Michigan) was not used" in n and "stored as rows by contract column" in n
        for n in got.notes
    )


class Saved:
    """A getter like a crawl's: it says which requests it already holds, binds to a source and keeps a log."""

    log = "its log"

    def __init__(self, held: tuple[Any, ...] = ()) -> None:
        self.held = held
        self.asked: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []

    def has(self, url: str, *args: Any, **kwargs: Any) -> bool:
        return (url, args, kwargs) == self.held

    def __call__(self, url: str, *args: Any, **kwargs: Any) -> Any:
        self.asked.append((url, args, kwargs))
        return fetch_of(url, b"x")


def test_a_request_already_saved_waits_for_nothing_and_every_other_one_is_passed_on_whole(
    tmp_path: Path,
) -> None:
    url, clock = "https://data.example.gov/a", Clock()
    get = Saved(held=(url, (1,), {"page": 2}))
    paced = PersistedPace(get, tmp_path, 10.0, clock=clock, sleep=clock.sleep)
    paced(url)  # sent: the pace starts here
    paced(url, 1, page=2)  # saved: nothing to wait for
    assert clock.slept == []
    paced(url, 3, page=4)
    assert clock.slept == [10.0]
    assert get.asked == [(url, (), {}), (url, (1,), {"page": 2}), (url, (3,), {"page": 4})]
    assert paced.log == "its log"


def test_the_pace_is_saved_for_the_host_before_the_request_is_sent(tmp_path: Path) -> None:
    clock, saved = Clock(), []

    def get(url: str) -> Any:
        saved.append(json.loads((tmp_path / "crawl_state" / "pace" / "data.example.gov.json").read_text()))
        return fetch_of(url, b"x")

    PersistedPace(get, tmp_path, 10.0, clock=clock, sleep=clock.sleep)("https://Data.Example.gov/a")
    assert saved == [{"host": "data.example.gov", "last_request_at": clock.now, "pace_s": 10.0}]
    with pytest.raises(ValueError, match="names no host"):
        PersistedPace(get, tmp_path, 10.0)("no-address")
    assert len(saved) == 1


def test_a_getter_bound_to_a_source_keeps_the_same_pace(tmp_path: Path) -> None:
    url, clock = "https://data.example.gov/a", Clock()
    bound = Saved()

    class Binds(Saved):
        def for_source(self, source: Any) -> Saved:
            assert source == "a source"
            return bound

    paced = PersistedPace(Binds(), tmp_path, 10.0, clock=clock, sleep=clock.sleep)
    paced(url)
    paced.for_source("a source")(url)
    assert clock.slept == [10.0] and bound.asked == [(url, (), {})]
    unbound = PersistedPace(Saved(), tmp_path, 10.0, clock=clock, sleep=clock.sleep)
    assert unbound.for_source("a source") is unbound


def test_a_place_whose_page_names_another_place_is_not_stored_and_its_pages_are_saved(
    reg: Registry, tmp_path: Path
) -> None:
    served = site_pages()
    served[url("C", "42", "N")] = page("C", "82", "N")  # code 42 now serves Wayne
    crawl = checkpoint.Crawl(
        lake=tmp_path, source=DS, scope="latest", config="c",
        raw=private.area(tmp_path, DS) / private.RAW_DIR,
        keep=lambda fetched: private.write_raw_private(tmp_path, reg.get(DS), [fetched]),
    )  # fmt: skip
    summary, _ = _fill(reg, tmp_path, crawl.wrap(Site(served)))
    assert summary.failed is None and summary.written == ["s-0", "c-82"]  # the places after it are read
    assert "page codes have moved" in summary.unread["c-42"]
    saved = crawl.saved(url("C", "42", "N"))
    assert saved is not None and saved.content == page("C", "82", "N")
    assert private.read_manifest(private.area(tmp_path, DS), "c-42") is None


def test_a_filled_store_is_listed_and_described_from_its_copy(reg: Registry, tmp_path: Path) -> None:
    _fill(reg, tmp_path, Site(site_pages()))

    def hosted() -> Engine:
        return Engine(registry=reg, lake=tmp_path, hub=None, fetch_at_run_time=True, hosted=True)

    read = hosted().manifest(DS)
    listed = hosted()
    listed.look_up([reg.get(DS)])
    summary = listed.held_manifest(DS)
    assert summary is not None and DS not in listed.manifests  # from the manifests, nothing loaded
    assert (summary.snapshot_id, summary.retrieved_at, summary.raw_sha256) == (
        read.snapshot_id,
        read.retrieved_at,
        read.raw_sha256,
    )
    out = str(tools.describe_dataset(reg, DS, hosted(), fmt="json"))
    assert read.retrieved_at[:10] in out
    assert not any(
        w in out for w in ("not fetched yet", "no copy loaded", "not loaded yet", "no copy of the data")
    )


def _hosted(reg: Registry, lake: Path, missed: list[str]) -> Engine:
    return Engine(
        registry=reg,
        lake=lake,
        hub=None,
        fetch_at_run_time=True,
        hosted=True,
        getter=Site({}),
        on_not_loaded=missed.append,
    )


def test_a_hosted_county_the_store_lacks_is_named_first_and_the_state_is_called_the_state(
    reg: Registry, tmp_path: Path
) -> None:
    _fill(reg, tmp_path, Site(site_pages()), only=["s-0", "c-42"])  # no Wayne
    missed: list[str] = []
    out = _series(reg, _hosted(reg, tmp_path, missed), ["Wayne County, Michigan"])
    assert isinstance(out, dict) and {r[0] for r in out["rows"]} == {"Michigan"}, out
    first = out["notes"][0]
    assert first.startswith("Wayne County, Michigan is not loaded here yet")
    assert "Michigan's own figures, not figures for Wayne County, Michigan" in first
    assert missed == [DS]


def test_a_hosted_county_with_no_state_figures_either_is_refused_by_name(
    reg: Registry, tmp_path: Path
) -> None:
    _fill(reg, tmp_path, Site(site_pages()), only=["c-42"])  # neither Michigan nor Wayne
    missed: list[str] = []
    out = _series(reg, _hosted(reg, tmp_path, missed), ["Wayne County, Michigan"])
    text = json.dumps(out)
    assert not out.get("rows") and "for Wayne County, Michigan aren't loaded here yet" in text, out
    assert missed and set(missed) == {DS}


def test_a_year_a_source_never_covers_is_not_called_not_loaded(reg: Registry, tmp_path: Path) -> None:
    missed: list[str] = []
    out = tools.get_series(
        reg,
        _hosted(reg, tmp_path, missed),
        condition="Chlamydia",
        locations=["Michigan"],
        year_start=1990,
        year_end=1991,
        source_id=DS,
        fmt="json",
    )
    text = json.dumps(out)
    assert "doesn't cover the years asked" in text and "loaded" not in text, out
    assert missed == []


def test_a_listing_of_a_store_of_rows_dates_it_by_its_rows_or_not_at_all() -> None:
    from health_data_registry.query import _store_summary

    ds = load_registry().get("idweek_abstracts")
    part = {"sha256": "a" * 64, "rows": 1, "complete": True, "written_at": "2026-12-30T00:00:00+00:00"}
    dated = {**part, "rows_retrieved_at": "2026-11-02T00:00:00+00:00"}
    got = private.PrivateRows([], "hub", [dated, {**dated, "rows_retrieved_at": "2026-11-01T00:00:00+00:00"}])
    assert _store_summary(ds, got).retrieved_at == "2026-11-02T00:00:00+00:00"
    assert _store_summary(ds, private.PrivateRows([], "hub", [dated, part])).retrieved_at == ""
    left = private.PrivateRows([], "hub", [dated], skipped=[("y2020", "saved earlier")])
    assert _store_summary(ds, left).partial


def test_only_a_store_with_an_unread_part_is_listed_to_fill(
    reg: Registry, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from health_data_registry import ingest

    _fill(reg, tmp_path, Site(site_pages()), only=["s-0", "c-42"])
    assert ingest.unread_jobs(reg, tmp_path, [DS]) == [DS]  # Wayne isn't stored
    _fill(reg, tmp_path, Site(site_pages()))
    held = private.read_summary(tmp_path, reg.get(DS))
    assert held is not None
    stored = {str(m["partition"]) for m in held.manifests}
    monkeypatch.setattr(
        "health_data_registry.private_fill.parts",
        lambda _ds: [p for p in parts(reg.get(DS)) if p.name in stored],
    )
    assert ingest.unread_jobs(reg, tmp_path, [DS]) == []
