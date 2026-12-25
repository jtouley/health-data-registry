"""store.py: what one load writes into the lake is what was fetched, and a load that may not be served never
replaces the copy that is."""

from __future__ import annotations

import hashlib
import json
import time
from collections.abc import Iterator, Sequence
from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from health_data_registry import staging
from health_data_registry.quality import PersonLevelFlagged, QualityBlocked
from health_data_registry.registry import Dataset, Registry
from health_data_registry.store import (
    Manifest,
    RawFetch,
    RawObjectCorrupt,
    build_snapshot,
    judge_snapshot,
    latest_snapshot,
    load_metadata,
    write_ndjson,
    write_raw,
)
from tests.conftest import RECORDS, raw_fetch

URL = "https://data.cdc.gov/resource/a.json"
EARLY = datetime(2026, 11, 1, 12, tzinfo=UTC)


@pytest.fixture
def michigan_clock(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """A machine whose own clock is not UTC, as a maintainer's is."""
    monkeypatch.setenv("TZ", "EST5")
    time.tzset()
    yield
    monkeypatch.undo()
    time.tzset()


def toy(registry: Registry) -> Dataset:
    return registry.get("toy_cases")


def load(
    lake: Path,
    ds: Dataset,
    records: Sequence[dict[str, Any]] = RECORDS,
    *,
    when: datetime = EARLY,
    **kw: Any,
) -> Manifest:
    lake.mkdir(exist_ok=True)
    page = lake.parent / "page.ndjson"
    write_ndjson(page, records)
    return build_snapshot(lake, ds, [raw_fetch(URL, records, when)], [page], **kw)


def served(lake: Path) -> str:
    found = latest_snapshot(lake, "toy_cases")
    assert found is not None
    return found[1].snapshot_id


def folder(lake: Path, m: Manifest) -> Path:
    (found,) = (lake / "datasets" / m.dataset).glob(f"*/{m.snapshot_id}")
    return found


def test_the_manifest_describes_the_bytes_and_files_it_sits_beside(
    registry: Registry, tmp_path: Path
) -> None:
    ds = toy(registry)
    lake = tmp_path / "lake"
    lake.mkdir()
    page = tmp_path / "page.ndjson"
    write_ndjson(page, RECORDS)
    michigan = timezone(timedelta(hours=-5))
    later = replace(raw_fetch(URL + "?p=2", [2], datetime(2026, 11, 2, 23, tzinfo=michigan)), method="POST",
                    request_index=1, request_sha256="b" * 64)  # fmt: skip
    first = raw_fetch(URL, [1], EARLY)
    m = build_snapshot(lake, ds, [later, first], [page], layouts={"v/w": "c" * 64}, rebuilt_from="earlier")
    out = folder(lake, m)
    on_disk = Manifest.read(out / "manifest.json")
    assert on_disk == m
    assert m.retrieved_at == "2026-11-03T04:00:00+00:00" and out.parent.name == "run_date=2026-11-03"
    assert m.source_urls == [later.url, first.url] and m.raw_sha256 == [later.sha256, first.sha256]
    assert [(lake / "raw" / s).read_bytes() for s in m.raw_sha256] == [b"[2]", b"[1]"]
    assert m.files == {
        name: hashlib.sha256((out / name).read_bytes()).hexdigest()
        for name in ("data.duckdb", "data.parquet")
    }
    assert m.row_count == len(RECORDS) and (m.dataset, m.partial) == ("toy_cases", False)
    assert (m.contract_version, m.contract_sha256) == (ds.contract.version, ds.contract_sha256)
    assert (m.semantic_version, m.catalog_status) == (ds.semantic.version, ds.entry.status)
    assert (m.licence, m.redistribution) == (ds.entry.licence.id, True)
    assert (m.layouts, m.rebuilt_from) == ({"v/w": "c" * 64}, "earlier")
    assert [r["request_sha256"] for r in m.method["requests"]] == ["b" * 64, None]
    assert set(m.silver["fields"]) == {k for r in RECORDS for k in r}
    assert served(lake) == m.snapshot_id and not list(lake.glob(".toy_cases-*"))


def test_a_load_keeps_its_records_and_set_aside_lines_under_its_own_id(
    registry: Registry, tmp_path: Path
) -> None:
    lake = tmp_path / "lake"
    rejected = [{"sha256": "d" * 64, "reason": "r"}, {"sha256": "e" * 64, "reason": "s"}]
    m = load(lake, toy(registry), rejected=rejected, unread=9, robots_overrides=[URL])
    kept = lake / "raw_records" / "toy_cases"
    assert (kept / f"{m.snapshot_id}.ndjson").read_bytes() == (tmp_path / "page.ndjson").read_bytes()
    lines = (kept / f"{m.snapshot_id}.rejected.jsonl").read_text().splitlines()
    assert [json.loads(line) for line in lines] == rejected
    assert json.loads((kept / f"{m.snapshot_id}.meta.json").read_text())["robots_overrides"] == [URL]
    assert any("9" in n for n in m.notes)  # the true count of unread records, not only the ones listed


@pytest.mark.parametrize("case", ["partial", "not redistributable"])
def test_a_sample_or_a_restricted_source_keeps_no_records(
    registry: Registry, tmp_path: Path, case: str
) -> None:
    ds = toy(registry)
    partial = case == "partial"
    if not partial:
        licence = ds.entry.licence.model_copy(update={"redistribution": False})
        ds = replace(ds, entry=ds.entry.model_copy(update={"licence": licence}))
    lake = tmp_path / "lake"
    m = load(lake, ds, partial=partial)
    assert not (lake / "raw_records").exists()
    assert (m.partial, m.redistribution) == (partial, partial)


def test_the_same_inputs_are_one_snapshot_and_a_sample_is_another(registry: Registry, tmp_path: Path) -> None:
    ds = toy(registry)
    lake = tmp_path / "lake"
    full = load(lake, ds)
    data = folder(lake, full) / "data.duckdb"
    before = data.stat().st_mtime_ns
    again = load(lake, ds)
    assert again.snapshot_id == full.snapshot_id and data.stat().st_mtime_ns == before
    assert load(lake, ds, partial=True).snapshot_id != full.snapshot_id


@pytest.mark.parametrize("partial", [False, True])
def test_only_a_full_load_is_held_to_every_declared_field(
    registry: Registry, tmp_path: Path, partial: bool
) -> None:
    renamed = [{k: v for k, v in r.items() if k != "m2"} for r in RECORDS]
    m = load(tmp_path / "lake", toy(registry), renamed, partial=partial)
    assert m.silver.get("absent") == (None if partial else ["m2"])
    assert ("fields" in m.silver) != partial


def test_a_copy_whose_data_is_gone_never_takes_the_served_place_back(
    registry: Registry, tmp_path: Path
) -> None:
    ds = toy(registry)
    lake = tmp_path / "lake"
    old = load(lake, ds)
    new = load(lake, ds, RECORDS[:2], when=EARLY + timedelta(days=1))
    assert served(lake) == new.snapshot_id
    (folder(lake, old) / "data.duckdb").unlink()
    assert judge_snapshot(folder(lake, old), ds)["rule_errors"]
    with pytest.raises(QualityBlocked):
        load(lake, ds)
    assert served(lake) == new.snapshot_id


@pytest.mark.parametrize("partial", [False, True])
def test_a_load_read_as_one_row_per_person_is_stored_and_never_served(
    registry: Registry, tmp_path: Path, partial: bool
) -> None:
    ds = toy(registry)
    lake = tmp_path / "lake"
    good = load(lake, ds)
    flagged = {"when": EARLY + timedelta(days=1), "partial": partial}
    with pytest.raises(PersonLevelFlagged):
        load(lake, ds, RECORDS[:2], person_level="one row each", **flagged)
    (kept,) = (lake / "datasets" / "toy_cases").glob("run_date=2026-11-02/*/manifest.json")
    assert Manifest.read(kept).person_level == "one row each"
    assert served(lake) == good.snapshot_id
    with pytest.raises(PersonLevelFlagged):  # the stored flag holds when the same bytes come again unflagged
        load(lake, ds, RECORDS[:2], **flagged)
    assert served(lake) == good.snapshot_id
    with pytest.raises(PersonLevelFlagged):  # and a flag raised later holds for a copy stored without one
        load(lake, ds, person_level="seen now")


@pytest.mark.parametrize(("kept_rows", "warned"), [(4, False), (3, False), (2, True)])
def test_a_copy_is_noted_only_when_it_lost_more_rows_than_the_configured_share(
    registry: Registry, tmp_path: Path, kept_rows: int, warned: bool
) -> None:
    config = (Path(__file__).resolve().parents[1] / "control_plane" / "ingestion.yaml").read_text("utf-8")
    (registry.root / "control_plane" / "ingestion.yaml").write_text(
        config.replace("row_drop_warn_fraction: 0.5", "row_drop_warn_fraction: 0.25")
    )
    ds = toy(registry)
    lake = tmp_path / "lake"
    four = [{**RECORDS[0], "year": str(2020 + i)} for i in range(4)]
    plain = load(lake, ds, four).notes
    second = [{**r, "m1": "1"} for r in four[:kept_rows]]
    notes = load(lake, ds, second, when=EARLY + timedelta(days=1)).notes
    assert len(notes) - len(plain) == int(warned)


def test_a_field_the_publisher_added_is_named_once_it_appears(registry: Registry, tmp_path: Path) -> None:
    ds = toy(registry)
    lake = tmp_path / "lake"
    plain = load(lake, ds).notes
    wider = [{**r, "zeta": "1", "alpha": "2"} for r in RECORDS]
    notes = load(lake, ds, wider, when=EARLY + timedelta(days=1)).notes
    (added,) = [n for n in notes if n not in plain]
    assert added.index("alpha") < added.index("zeta")
    later = load(lake, ds, wider[:-1], when=EARLY + timedelta(days=2)).notes
    assert not any("zeta" in n for n in later)


def test_a_snapshot_needs_something_fetched(registry: Registry, tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        build_snapshot(tmp_path, toy(registry), [], [])
    assert not list(tmp_path.glob("datasets"))


@pytest.mark.usefixtures("michigan_clock")
def test_the_load_record_names_each_request_and_the_load(registry: Registry) -> None:
    eastern = timezone(timedelta(hours=-5))
    get = raw_fetch(URL, [1], datetime(2026, 11, 1, 7, tzinfo=eastern))
    post = replace(get, method="POST", request_index=2, request_sha256="f" * 64)
    doc = load_metadata(toy(registry), "sid", [get, post], robots_overrides=["b", "a", "b"])
    assert (doc["dataset"], doc["snapshot_id"], doc["robots_overrides"]) == ("toy_cases", "sid", ["b", "a"])
    plain, posted = doc["fetches"]
    assert plain["retrieved_at"] == "2026-11-01T12:00:00+00:00" and "method" not in plain
    assert (posted["method"], posted["request_index"], posted["request_sha256"]) == ("POST", 2, "f" * 64)


def fetched(content: bytes, sha256: str | None = None) -> RawFetch:
    return RawFetch(URL, content, sha256 or hashlib.sha256(content).hexdigest(), EARLY)


@pytest.mark.parametrize(
    "bad",
    [
        fetched(b"abc", "0" * 64),  # not the bytes it names
        fetched(b"", "../escape"),  # not a sha256, so never a path
        fetched(b"", hashlib.sha256(b"gone").hexdigest()),  # streamed earlier, and no longer there
    ],
)
def test_bytes_that_cannot_be_vouched_for_are_never_stored(tmp_path: Path, bad: RawFetch) -> None:
    lake = tmp_path / "lake"
    with pytest.raises(ValueError):
        write_raw(lake, [bad])
    assert not list((lake / "raw").iterdir()) and not (lake / "escape").exists()


@pytest.mark.parametrize("again", [b"abc", b""])
def test_a_stored_object_is_checked_again_whenever_it_is_reused(tmp_path: Path, again: bytes) -> None:
    lake = tmp_path / "a" / "lake"  # not made yet
    good = fetched(b"abc")
    empty = fetched(b"")
    write_raw(lake, [good, empty])
    stored = lake / "raw" / good.sha256
    assert stored.read_bytes() == b"abc" and (lake / "raw" / empty.sha256).read_bytes() == b""
    write_raw(lake, [fetched(again, good.sha256), fetched(b"next")])
    assert len(list((lake / "raw").iterdir())) == 3  # the later fetch was still stored, and no temporary file
    stored.write_bytes(b"ab")
    with pytest.raises(RawObjectCorrupt):
        write_raw(lake, [fetched(again, good.sha256)])
    assert stored.read_bytes() == b"ab"


def test_the_row_guards_finding_on_the_staged_rows_holds_the_load(
    registry: Registry, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = staging.stage_entry

    def found(*args: Any, **kw: Any) -> Any:
        # As stage_entry does for a source with staging steps: the finding comes back only to a load being stored.
        assert kw["flag_person_level"]
        return replace(real(*args, **kw), person_level="one row each")

    monkeypatch.setattr(staging, "stage_entry", found)
    lake = tmp_path / "lake"
    with pytest.raises(PersonLevelFlagged):
        load(lake, toy(registry))
    (kept,) = (lake / "datasets" / "toy_cases").glob("*/*/manifest.json")
    assert Manifest.read(kept).person_level == "one row each"
    assert latest_snapshot(lake, "toy_cases") is None


def test_a_load_that_fails_part_way_leaves_no_working_folder(registry: Registry, tmp_path: Path) -> None:
    lake = tmp_path / "lake"
    lake.mkdir()
    with pytest.raises(Exception, match="."):
        build_snapshot(lake, toy(registry), [raw_fetch(URL, RECORDS)], [tmp_path / "missing.ndjson"])
    assert [p.name for p in lake.iterdir()] == ["raw"]


def test_a_sample_is_read_again_even_when_a_check_could_not_run(registry: Registry, tmp_path: Path) -> None:
    ds = toy(registry)
    lake = tmp_path / "lake"
    sample = load(lake, ds, partial=True)
    (folder(lake, sample) / "data.duckdb").unlink()
    assert load(lake, ds, partial=True).snapshot_id == served(lake)
