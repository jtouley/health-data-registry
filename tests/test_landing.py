"""Ingestion (landing.py, crawl.py): every response is saved and listed before anything reads it, large files are
streamed and parsed from disk, and a parse needs no network."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from health_data_registry import adapters, crawl, fetch, landing, staging
from health_data_registry.adapters import https_csv, pages, row_guard
from health_data_registry.crawl import CantRebuild, parse_landed, refresh_dataset
from health_data_registry.quality import QualityBlocked
from health_data_registry.registry import Dataset, Registry, load_registry
from health_data_registry.store import RawFetch, latest_snapshot
from tests.clock_helpers import local_clock
from tests.conftest import RECORDS, raw_fetch

ROOT = Path(__file__).resolve().parents[1]


def wide_file(ds: Dataset, values: list[str]) -> bytes:
    """A made-up wide file of the source's columns, one line per value, repeated across the line."""
    (pivot,) = ds.entry.source.extensions
    args = pivot.args
    header = [*args["keep"], *(f"{stub}{year}" for stub in args["stubs"] for year in args["expected_keys"])]
    return "\n".join([",".join(header), *(",".join(v for _ in header) for v in values)]).encode("utf-8")


def five_counties() -> tuple[Dataset, bytes]:
    """A made-up wide file of five lines, and the source that reads it."""
    ds = load_registry().get("census_county_pop")
    return ds, wide_file(ds, [str(n) for n in range(1, 6)])


def manifest(lake: Path) -> dict[str, Any]:
    found = landing.latest_landed(lake, "toy_cases")
    assert found is not None
    return found


def serve(url: str) -> RawFetch:
    return raw_fetch(url, RECORDS if "offset=0" in url else [])


def test_the_manifest_lists_what_arrived(tmp_path: Path, registry: Registry) -> None:
    refresh_dataset(registry.get("toy_cases"), tmp_path, serve)
    doc = manifest(tmp_path)
    assert doc["fetched_all"] is True and doc["got"] == len(doc["fetches"]) > 0 and doc["problem"] is None
    for f in doc["fetches"]:
        assert f["size"] == (tmp_path / "raw" / f["sha256"]).stat().st_size
        assert f["url"] and f["retrieved_at"] and f["status"] == 200 and f["method"] == "GET"


def test_a_response_that_cant_be_parsed_is_saved_and_listed(tmp_path: Path, registry: Registry) -> None:
    def garbled(url: str) -> RawFetch:
        body = b"not json"
        return RawFetch(url, body, hashlib.sha256(body).hexdigest(), raw_fetch(url, []).retrieved_at)

    with pytest.raises(ValueError, match="invalid JSON"):
        refresh_dataset(registry.get("toy_cases"), tmp_path, garbled)
    doc = manifest(tmp_path)
    assert doc["got"] == 1 and "invalid JSON" in doc["problem"]
    assert (tmp_path / "raw" / doc["fetches"][0]["sha256"]).read_bytes() == b"not json"


def test_a_parse_reads_the_saved_bytes_with_no_network(tmp_path: Path, registry: Registry) -> None:
    ds = registry.get("toy_cases")
    first = refresh_dataset(ds, tmp_path, serve)
    again = parse_landed(ds, tmp_path)  # there is no getter to ask
    assert (again.snapshot_id, again.row_count) == (first.snapshot_id, first.row_count)
    assert len(list((tmp_path / "landing" / "toy_cases").glob("*.json"))) == 1


def test_a_parse_with_nothing_saved_says_so(tmp_path: Path, registry: Registry) -> None:
    with pytest.raises(CantRebuild, match="nothing has been saved"):
        parse_landed(registry.get("toy_cases"), tmp_path)


class _Lake:
    def __init__(self, lake: Path, source: str) -> None:
        self.lake, self.source = lake, source


def _limits(tmp_path: Path, source: str) -> tuple[dict[str, Any], dict[str, Any]]:
    reg = load_registry()
    return crawl._ingesting(reg, _Lake(tmp_path, source))(reg.get(source).entry.source)


def test_only_a_type_that_reads_files_gets_the_big_ceiling(tmp_path: Path) -> None:
    cfg = landing.ingestion(ROOT)
    assert cfg is not None
    by_kind = {ds.entry.source.kind: ds.id for ds in load_registry() if ds.entry.tier != "private"}
    streamed, _ = _limits(tmp_path, by_kind["https_csv"])
    assert streamed["max_bytes"] > cfg.max_in_memory_bytes and streamed["spool"] == tmp_path / "raw"
    for kind in ("https_file", "socrata"):
        plain, browser = _limits(tmp_path, by_kind[kind])
        assert plain["max_bytes"] == browser["max_bytes"] == cfg.max_in_memory_bytes


def test_a_private_source_is_never_spooled_into_the_shared_raw_folder(tmp_path: Path) -> None:
    held = next(ds for ds in load_registry() if ds.entry.tier == "private")
    plain, _ = _limits(tmp_path, held.id)
    assert "spool" not in plain


def test_a_full_disk_says_so(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(landing.Ingestion, "room", lambda *_: 0)
    with pytest.raises(fetch.FetchRefused, match="disk this runs on is full") as e:
        _limits(tmp_path, "census_county_pop")
    assert e.value.code == "disk_full"


def test_a_body_is_streamed_to_disk_and_hashed_as_it_arrives(tmp_path: Path) -> None:
    with (tmp_path / "part").open("wb") as sink:
        body = fetch._BoundedBody(None, 10, sink)
        body.feed(b"abc")
        body.feed(b"def")
        assert body.finish() == b""
    assert (tmp_path / "part").read_bytes() == b"abcdef"
    assert body.digest.hexdigest() == hashlib.sha256(b"abcdef").hexdigest()
    with pytest.raises(fetch.FetchRefused, match="larger than"):
        body.feed(b"12345")


def test_a_large_csv_is_parsed_from_disk_in_chunks(
    tmp_path: Path, registry: Registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    ds, data = five_counties()
    (tmp_path / "big").write_bytes(data)
    on_disk = RawFetch(
        ds.entry.source.api_url, b"", hashlib.sha256(data).hexdigest(), raw_fetch("u", []).retrieved_at,
        path=tmp_path / "big",
    )  # fmt: skip
    monkeypatch.setattr(https_csv, "CHUNK_ROWS", 2)
    got = list(pages(ds.entry, lambda _url: on_disk))
    assert len(got) == 3
    whole = list(
        pages(ds.entry, lambda _url: RawFetch(on_disk.url, data, on_disk.sha256, on_disk.retrieved_at))
    )
    assert [r for p in got for r in p.records] == whole[0].records


def test_a_failed_fetch_leaves_a_manifest_of_what_did_arrive(tmp_path: Path, registry: Registry) -> None:
    def refused(url: str) -> RawFetch:
        raise fetch.FetchRefused("blocked", "no")

    with pytest.raises(fetch.FetchRefused):
        refresh_dataset(registry.get("toy_cases"), tmp_path, refused)
    doc = manifest(tmp_path)
    assert (doc["got"], doc["fetched_all"]) == (0, False) and "no" in doc["problem"]
    assert json.dumps(doc)


def test_a_record_that_cant_be_read_is_listed_with_why_and_never_its_text(
    tmp_path: Path, registry: Registry
) -> None:
    def with_a_bad_row(url: str) -> RawFetch:
        return raw_fetch(url, [*RECORDS, "stray"] if "offset=0" in url else [])

    m = refresh_dataset(registry.get("toy_cases"), tmp_path, with_a_bad_row)
    kept = tmp_path / "raw_records" / "toy_cases" / f"{m.snapshot_id}.rejected.jsonl"
    sha = hashlib.sha256(b'"stray"').hexdigest()
    assert json.loads(kept.read_text()) == {"sha256": sha, "reason": "not a JSON object"}
    assert m.row_count == len(RECORDS)
    assert any("couldn't be read" in n for n in m.notes)


def test_a_ragged_csv_line_is_set_aside_and_the_rest_read() -> None:
    ds = load_registry().get("census_county_pop")
    data = wide_file(ds, ["1"]) + b"\n1,2"
    fetched = RawFetch(ds.entry.source.api_url, data, "0" * 64, raw_fetch("u", []).retrieved_at)
    (page,) = pages(ds.entry, lambda _url: fetched)
    # where it is and why, never its values: the person-level guard can't judge a line with no columns
    assert page.records and page.rejected == (
        {
            "sha256": hashlib.sha256(b'["1", "2"]').hexdigest(),
            "reason": "line 3 does not have one value per column",
        },
    )


def test_a_response_with_no_row_in_it_is_kept_and_never_typed(tmp_path: Path, registry: Registry) -> None:
    def not_rows(url: str) -> RawFetch:
        return raw_fetch(url, [1, 2] if "offset=0" in url else [])

    with pytest.raises(QualityBlocked):
        refresh_dataset(registry.get("toy_cases"), tmp_path, not_rows)
    listed = manifest(tmp_path)["fetches"]
    assert listed and all((tmp_path / "raw" / f["sha256"]).is_file() for f in listed)
    (kept,) = (tmp_path / "raw_records" / "toy_cases").glob("*.rejected.jsonl")
    assert [json.loads(line)["reason"] for line in kept.read_text().splitlines()] == ["not a JSON object"] * 2
    assert latest_snapshot(tmp_path, "toy_cases") is None


def test_a_copy_that_lost_most_rows_or_gained_a_field_says_so(tmp_path: Path, registry: Registry) -> None:
    (registry.root / "control_plane").mkdir(exist_ok=True)
    config = (ROOT / "control_plane" / "ingestion.yaml").read_text(encoding="utf-8")
    (registry.root / "control_plane" / "ingestion.yaml").write_text(config)
    ds = registry.get("toy_cases")
    refresh_dataset(ds, tmp_path, serve)

    def fewer(url: str) -> RawFetch:
        return raw_fetch(url, [{**RECORDS[0], "extra": "1"}] if "offset=0" in url else [])

    notes = " ".join(refresh_dataset(ds, tmp_path, fewer).notes)
    assert f"This copy has 1 rows; the one before it had {len(RECORDS)}" in notes
    assert "The publisher now also sends: extra" in notes


def test_a_field_new_only_because_we_read_the_source_another_way_is_not_the_publishers(
    tmp_path: Path, registry: Registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    """census_county_pop's case (#162): once the pivot left the load, its copy held the file's own year columns, which
    the Census Bureau had sent all along."""
    ds = registry.get("toy_cases")
    refresh_dataset(ds, tmp_path, serve)

    def with_extra(url: str) -> RawFetch:
        return raw_fetch(url, [{**r, "extra": "1"} for r in RECORDS] if "offset=0" in url else [])

    monkeypatch.setattr(adapters, "method_digest", lambda entry: "another way of reading")
    assert "publisher now also sends" not in " ".join(refresh_dataset(ds, tmp_path, with_extra).notes)


def test_the_name_a_catalog_entry_gives_a_pivoted_column_never_quiets_the_person_level_guard() -> None:
    """The guard reads the file's own columns and values before staging reshapes them, so "POPESTIMATE count" (the
    catalog's name) hides nothing: a file counting one person a row is flagged on a load and refused on a live read."""
    ds = load_registry().get("census_state_pop_age")
    row_guard.check_grain("staged", sorted(staging.made_fields(ds.entry)))  # the name alone reads as a count
    fields = [c.source_field for c in ds.contract.columns]

    def sends(value: str) -> Any:
        return lambda url: replace(raw_fetch(url, []), content=wide_file(ds, [value] * 3))

    (page,) = pages(ds.entry, sends("1"), fields=fields)
    assert "counts 1 on most rows" in page.person_level
    assert len(page.records) == 3  # kept, and flagged
    with pytest.raises(row_guard.RowLevelRefused, match="counts 1 on most rows"):
        list(pages(ds.entry, sends("1"), fields=fields, live=True))
    (page,) = pages(ds.entry, sends("250"), fields=fields)
    assert page.person_level == ""


def test_a_file_parsed_in_chunks_is_hashed_once_not_once_a_page(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ds, data = five_counties()
    fetched = RawFetch(
        ds.entry.source.api_url, data, hashlib.sha256(data).hexdigest(), raw_fetch("u", []).retrieved_at
    )
    monkeypatch.setattr(https_csv, "CHUNK_ROWS", 2)
    monkeypatch.setattr(https_csv, "_chunks", _by_two(https_csv._chunks))
    written: list[str] = []
    real = crawl.write_raw
    monkeypatch.setattr(
        crawl, "write_raw", lambda lake, f: written.extend(x.sha256 for x in f) or real(lake, f)
    )
    monkeypatch.setattr(crawl, "build_snapshot", lambda *_a, **_k: None)
    crawl._refresh(ds, tmp_path, lambda _url: fetched, max_rows=None, land=False)
    assert written == [fetched.sha256]


def _by_two(chunks: Any) -> Any:
    def cut(entry: Any, raw: RawFetch) -> Any:
        for records, rejected in chunks(entry, raw):
            for at in range(0, len(records), 2):
                yield records[at : at + 2], rejected

    return cut


def test_unreadable_records_past_the_kept_number_are_still_counted(
    tmp_path: Path, registry: Registry
) -> None:
    root = registry.root / "control_plane"
    root.mkdir(exist_ok=True)
    config = (ROOT / "control_plane" / "ingestion.yaml").read_text(encoding="utf-8")
    (root / "ingestion.yaml").write_text(config.replace("rejected_kept: 10000", "rejected_kept: 2"))

    def bad(url: str) -> RawFetch:
        return raw_fetch(url, [*RECORDS, "a", "b", "c"] if "offset=0" in url else [])

    m = refresh_dataset(registry.get("toy_cases"), tmp_path / "lake", bad)
    kept = tmp_path / "lake" / "raw_records" / "toy_cases" / f"{m.snapshot_id}.rejected.jsonl"
    assert len(kept.read_text().splitlines()) == 2
    assert any(n.startswith("3 record(s)") for n in m.notes)


def test_the_row_drop_fraction_is_the_one_beside_the_registry_that_loaded(
    tmp_path: Path, registry: Registry
) -> None:
    (registry.root / "control_plane").mkdir(exist_ok=True)
    config = (ROOT / "control_plane" / "ingestion.yaml").read_text(encoding="utf-8")
    any_drop = config.replace("row_drop_warn_fraction: 0.5", "row_drop_warn_fraction: 0")
    (registry.root / "control_plane" / "ingestion.yaml").write_text(any_drop)
    ds = registry.get("toy_cases")
    refresh_dataset(ds, tmp_path, serve)

    def one_fewer(url: str) -> RawFetch:
        return raw_fetch(url, RECORDS[:-1] if "offset=0" in url else [])

    notes = " ".join(refresh_dataset(ds, tmp_path, one_fewer).notes)
    assert f"This copy has {len(RECORDS) - 1} rows; the one before it had {len(RECORDS)}" in notes


def posted(body: bytes, index: int) -> RawFetch:
    michigan = timezone(timedelta(hours=-5))
    return RawFetch(
        "https://data.cdc.gov/view", body, hashlib.sha256(body).hexdigest(),
        datetime(2026, 11, 1, 7, tzinfo=michigan), capture_url="https://data.cdc.gov/capture",
        method="POST", request_index=index, request_sha256="f" * 64,
    )  # fmt: skip


def test_each_load_has_its_own_manifest_stamped_in_utc(tmp_path: Path, registry: Registry) -> None:
    entry = registry.get("toy_cases").entry
    before = datetime.now(UTC).strftime("%Y%m%dT%H%M%S")
    with local_clock():
        loads = [landing.Landing(tmp_path, entry) for _ in range(2)]
        for n, land in enumerate(loads):
            land.keep(posted(b"x" * (n + 1), n))
    after = datetime.now(UTC).strftime("%Y%m%dT%H%M%S")
    assert loads[0].path != loads[1].path
    assert all(before <= land.path.name[:15] <= after for land in loads)
    latest = landing.latest_landed(tmp_path, "toy_cases")
    assert latest is not None and latest["fetches"][0]["size"] == 2


def test_each_response_is_saved_and_recorded_as_it_arrives(tmp_path: Path, registry: Registry) -> None:
    lake = tmp_path / "lake"
    land = landing.Landing(lake, registry.get("toy_cases").entry)
    first = posted(b"abc", 0)
    with local_clock():
        assert land.keep(first) is first
    assert (lake / "raw" / first.sha256).read_bytes() == b"abc"
    assert landing.latest_landed(lake, "toy_cases") == {
        "dataset": "toy_cases", "method": "socrata", "expected": None, "got": 1, "fetched_all": False,
        "problem": None,
        "fetches": [{
            "url": first.url, "retrieved_at": "2026-11-01T12:00:00+00:00", "sha256": first.sha256, "size": 3,
            "status": 200, "method": "POST", "capture_url": first.capture_url, "request_index": 0,
            "request_sha256": "f" * 64,
        }],
    }  # fmt: skip
    land.keep(posted(b"defg", 1))
    land.save(fetched_all=True)
    doc = landing.latest_landed(lake, "toy_cases")
    assert doc is not None
    assert (doc["got"], [f["size"] for f in doc["fetches"]], doc["fetched_all"]) == (2, [3, 4], True)
    assert land.path.parent == lake / "landing" / "toy_cases"
    assert list(land.path.parent.iterdir()) == [land.path]  # no temporary file left, and one manifest a load


@pytest.mark.parametrize("how", ["plain", "get", "bound", "declared"])
def test_every_way_of_asking_saves_the_response_before_handing_it_over(
    tmp_path: Path, registry: Registry, how: str
) -> None:
    entry = registry.get("toy_cases").entry
    asked: list[tuple[Any, ...]] = []

    def one(*args: Any) -> RawFetch:
        asked.append(args)
        return posted(b"abc", 0)

    def unbound(url: str) -> RawFetch:
        raise AssertionError("the getter bound to the source was lost")

    def bind(source: Any, getter: Any) -> Any:
        assert source is entry.source
        return getter

    def every(url: str) -> Iterator[RawFetch]:
        asked.append((url,))
        yield posted(b"abc", 0)
        yield posted(b"defg", 1)

    land = landing.Landing(tmp_path, entry)
    polite = crawl.PoliteGetter(
        unbound if how == "bound" else one, [],
        bound=lambda s: bind(s, one), declarer=lambda s: bind(s, every),
    )  # fmt: skip
    wrapped = land.wrap(one if how == "plain" else polite)
    if how == "plain":
        got = [wrapped("u")]
    elif how == "get":
        got = [wrapped.get("u")]
    elif how == "bound":
        got = [wrapped.for_source(entry.source)("u")]
    else:
        send = wrapped.declared_for(entry.source)
        got = list(send("u"))
    assert asked == [("u",)]
    listed = landing.latest_landed(tmp_path, "toy_cases")
    assert listed is not None
    assert [f["sha256"] for f in listed["fetches"]] == [f.sha256 for f in got]
    assert all((tmp_path / "raw" / f.sha256).read_bytes() == f.content for f in got)


def test_a_getter_that_binds_nothing_still_binds_nothing_once_wrapped(
    tmp_path: Path, registry: Registry
) -> None:
    entry = registry.get("toy_cases").entry
    wrapped = landing.Landing(tmp_path, entry).wrap(crawl.PoliteGetter(serve, []))
    assert wrapped.bound is None and wrapped.declared_for(entry.source) is None


def test_a_load_knows_how_many_responses_to_expect_where_the_source_says() -> None:
    reg = load_registry()
    declared = reg.get("cdc_fluview_ilinet").entry
    bodies = declared.source.config().request.payloads()
    assert landing.expected_fetches(declared) == len(bodies)
    by_kind = {ds.entry.source.kind: ds.entry for ds in reg}
    assert landing.expected_fetches(by_kind["https_csv"]) == 1
    assert landing.expected_fetches(by_kind["socrata"]) is None


def test_a_later_person_level_finding_keeps_the_earlier_ones(tmp_path: Path) -> None:
    landing.flag_person_level(tmp_path, "toy_cases", "2023", "made-up field", ["b", "a", "b"])
    landing.flag_person_level(tmp_path, "toy_cases", "2024", "another", ["c"])
    held = json.loads((tmp_path / "crawl_state" / "person_level" / "toy_cases.json").read_text())
    assert held == {
        "2023": {"reason": "made-up field", "sha256": ["a", "b"]},
        "2024": {"reason": "another", "sha256": ["c"]},
    }
