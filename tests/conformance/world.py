"""The synthetic world every conformance case runs in: the real registry, a lake built from each contract's
synthetic rows, and the live-only sources held in memory the way a live read holds them."""

from __future__ import annotations

import time
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from health_data_registry.live import LiveTable, is_live
from health_data_registry.quality import QualityBlocked
from health_data_registry.query import Engine
from health_data_registry.registry import Dataset, Registry, load_registry
from health_data_registry.store import Manifest, build_snapshot, write_ndjson
from tests.conformance import synth
from tests.conformance.cases import World, tool_caller
from tests.conftest import raw_fetch

ROOT = Path(__file__).resolve().parents[2]


def live_manifest(ds: Dataset, n: int) -> Manifest:
    return Manifest(
        dataset=ds.id, snapshot_id="live-20261124T000000Z-000000000000", contract_version=ds.contract.version,
        semantic_version=ds.semantic.version, catalog_status=ds.entry.status,
        retrieved_at="2026-11-24T00:00:00+00:00", source_urls=[ds.entry.source.landing_url],
        raw_sha256=["0" * 64], row_count=n, licence=ds.entry.licence.id, redistribution=False, partial=False,
        origin="publisher", notes=["Data from the publisher (synthetic conformance rows)."],
    )  # fmt: skip


def with_denominators(registry: Registry, ids: Iterable[str]) -> set[str]:
    """The sources asked for and every population source: a rate tool reads its denominator from there."""
    return set(ids) | {d.id for d in registry if any(s.measure == "population" for s in d.semantic.series)}


def build_lake(
    registry: Registry, lake: Path, work: Path, only: Iterable[str] | None = None
) -> tuple[dict[str, synth.Fixture], set[str]]:
    """Write every stored source's synthetic snapshot. Returns the fixtures and the sources whose synthetic rows
    break one of their contract's error-severity rules (served with that rule run as a warning)."""
    fixtures: dict[str, synth.Fixture] = {}
    relax: set[str] = set()
    lake.mkdir(parents=True, exist_ok=True)
    for ds in registry:
        if ds.entry.tier == "private" or (
            only is not None and ds.id not in with_denominators(registry, only)
        ):
            continue
        fx = synth.build(ds)
        fixtures[ds.id] = fx
        if not fx.rows:
            continue
        recs = fx.records()
        f = work / f"{ds.id}.ndjson"
        write_ndjson(f, recs)
        fetch = raw_fetch(ds.entry.source.landing_url, recs)
        # A live source is never stored by the server; its rows are checked here in a lake of the test's own,
        # with the same rules, to know whether it must be served with them relaxed.
        target = work / "live-check" if is_live(ds) else lake
        try:
            build_snapshot(target, ds, [fetch], [f])
        except QualityBlocked:
            relax.add(ds.id)
            if not is_live(ds):
                build_snapshot(lake, synth.relaxed(ds), [fetch], [f])
    return fixtures, relax


def make_world(work: Path, only: Iterable[str] | None = None) -> World:
    real = load_registry(ROOT)
    fixtures, relax = build_lake(real, work / "lake", work, only)
    registry = synth.registry_with(real, relax)
    engine = Engine(registry=registry, lake=work / "lake", hub=None, fetch_at_run_time=False)
    hold_live(engine, registry, fixtures)
    return World(registry=registry, engine=engine, fixtures=fixtures, call=tool_caller(registry, engine))


def hold_live(engine: Engine, registry: Registry, fixtures: dict[str, synth.Fixture]) -> None:
    """Live-only sources are never stored: their synthetic rows are held in memory, as a live read holds them."""
    for ds in registry:
        if is_live(ds) and fixtures.get(ds.id) and fixtures[ds.id].rows:
            recs: list[dict[str, Any]] = fixtures[ds.id].records()
            engine._live[ds.id] = LiveTable(
                records=recs, manifest=live_manifest(ds, len(recs)), fetched=time.monotonic()
            )
