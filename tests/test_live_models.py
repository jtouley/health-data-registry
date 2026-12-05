"""Live-only sources have staging, intermediate and mart models, run in memory on each live read and never stored.

The maintainer's decision of 2 Dec 2026 (ADR 0009's note): `make contracts` generates the same layers for the
live-only sources (licence redistribution: false, read live) as for stored ones, disabled on the lake, and compiles
their SQL once into live_models.yml. On a live read the server runs that SQL in an in-memory DuckDB, staging, then
intermediate, then the mart, and answers from the mart. These tests use synthetic records only (hard rule 5).
"""

from __future__ import annotations

import json
import os
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from typing import Any

import duckdb
import jinja2
import pytest
import yaml

from health_data_registry import transform_gen as tg
from health_data_registry.dbt_raw import PROVENANCE
from health_data_registry.live import (
    LiveModelsUnavailable,
    LiveProvenance,
    LiveTable,
    compiled_models_file,
    live_provenance,
    load_live,
    models_for,
)
from health_data_registry.query import Engine
from health_data_registry.registry import Registry, load_registry
from health_data_registry.release_gate import expected_from
from health_data_registry.store import Manifest

REPO = Path(__file__).resolve().parents[1]
FIXTURES = REPO / "tests" / "fixtures" / "transform" / "raw_records"
# Which sources are live-only comes from the catalog alone: a licence that forbids redistribution and no private
# store. No dataset id is written here.
LIVE = tuple(
    sorted(
        ds.id
        for ds in load_registry(REPO)
        if not ds.entry.licence.redistribution and not ds.entry.private_store
    )
)


def _records(dataset_id: str) -> list[dict[str, Any]]:
    """The source's synthetic fixture records (tests/fixtures/transform), as a live read would hold them."""
    (fixture,) = (FIXTURES / dataset_id).glob("*.ndjson")
    return [json.loads(line) for line in fixture.read_text(encoding="utf-8").splitlines()]


@pytest.fixture(scope="module")
def reg() -> Registry:
    return load_registry(REPO)


def test_the_live_only_sources_are_the_ones_read_live(reg: Registry) -> None:
    assert LIVE, "the catalog has live-only sources; this file tests their models"
    assert sorted(ds.id for ds in tg.live_only(reg)) == list(LIVE)
    assert all(not ds.entry.licence.redistribution for ds in tg.live_only(reg))
    assert not {ds.id for ds in tg.stored(reg)} & set(LIVE)


@pytest.mark.parametrize("dataset_id", LIVE)
def test_each_live_only_source_has_three_layers_off_on_the_lake(reg: Registry, dataset_id: str) -> None:
    files = tg.generate(reg)
    ds = reg.get(dataset_id)
    models = tg.live_model_files(reg, ds)
    assert [p.parent.name for p, _m in models] == ["staging", "intermediate", "marts"]
    for path, materialized in models:
        assert (
            tg.LIVE_CONFIG + "\n" in files[path]
        )  # disabled unless the var says so: never built on the lake
        (model,) = yaml.safe_load(files[path.with_suffix(".yml")])["models"]
        assert tg.LIVE_TAG in model["config"]["tags"]
        assert model["config"].get("materialized", materialized) == materialized
    # The mart is generated from its model contract, reading int_<id> (contracts/models).
    _contract_path, mart = tg.live_mart(reg, ds)
    assert tg.mart_source(mart) == dataset_id
    assert f"{{{{ ref('int_{dataset_id}') }}}}" in files[models[-1][0]]
    raw = {t["name"]: t for t in yaml.safe_load(files[tg.SOURCES_FILE])["sources"][0]["tables"]}
    assert raw[dataset_id]["meta"]["live_only"] is True
    assert all("live_only" not in raw[ds.id]["meta"] for ds in tg.stored(reg))


def test_stored_models_are_not_tagged_live_only(reg: Registry) -> None:
    files = tg.generate(reg)
    for ds in tg.stored(reg):
        assert tg.LIVE_CONFIG not in files[tg.STAGING_DIR / f"stg_{ds.id}.sql"]
        assert tg.LIVE_CONFIG not in files[tg.INTERMEDIATE_DIR / f"int_{ds.id}.sql"]


def test_nothing_enabled_on_the_lake_reads_a_live_only_model(reg: Registry) -> None:
    """With the var off (the lake's refresh build), every live-only model is disabled, so a model or unit test that
    stays enabled and refs one would break that build; `make transform` always sets the var, so this is the PR-time
    check of the configuration it never builds."""
    live = tg.live_model_names(reg)
    models = REPO / "transform" / "models"
    for path in sorted(models.rglob("*.sql")):
        text = path.read_text(encoding="utf-8")
        if path.stem in live:
            assert tg.LIVE_CONFIG in text, path
            continue
        assert tg.LIVE_CONFIG not in text, path
        refs = {name for name in live if f"ref('{name}')" in text or f'ref("{name}")' in text}
        assert not refs, f"{path} is enabled on the lake and reads {sorted(refs)}"
    for path in sorted(models.rglob("*.yml")):
        doc = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        for test in doc.get("unit_tests") or []:
            reads = {test.get("model"), *(g.get("input", "") for g in test.get("given") or [])}
            if any(name and any(m in str(name) for m in live) for name in reads):
                enabled = str((test.get("config") or {}).get("enabled", ""))
                assert tg.LIVE_VAR in enabled, f"{path}: unit test {test.get('name')} is enabled on the lake"


def test_a_live_only_source_with_a_period_model_is_refused(
    reg: Registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A running-total metric's period model would be enabled on the lake while the model it reads is not, and the
    live read doesn't run it: refused at make contracts rather than built half-way."""
    real = tg.period_models
    monkeypatch.setattr(
        tg,
        "period_models",
        lambda ds: (
            {tg.INTERMEDIATE_DIR / f"int_{ds.id}_by_year.sql": ""} if tg.is_live_only(ds) else real(ds)
        ),
    )
    with pytest.raises(ValueError, match="runs no period model"):
        tg.generate(reg)


def test_the_release_gate_never_expects_a_live_only_model_from_the_lake(reg: Registry) -> None:
    expected = expected_from(reg)
    assert not expected.models & tg.live_model_names(reg)
    assert {f"stg_{ds.id}" for ds in tg.stored(reg)} <= expected.models
    assert not any(name.startswith(LIVE) for name in expected.tests)


def _render(text: str, dataset_id: str) -> str:
    """The dbt model as Jinja renders it, with source() and ref() naming the in-memory relations, config() and the
    var on, as dbt's compile does (make transform checks dbt's own compiled SQL the same way)."""
    env = jinja2.Environment(
        undefined=jinja2.StrictUndefined,
        autoescape=jinja2.select_autoescape(enabled_extensions=(), default_for_string=False),  # SQL, not HTML
    )
    return env.from_string(text).render(
        source=lambda _schema, name: f'"_live_raw_{name}"',
        ref=lambda name: f'"{name}"',
        config=lambda **_kw: "",
        var=lambda name, default=None: True if name == tg.LIVE_VAR else default,
    )


@pytest.mark.parametrize("dataset_id", LIVE)
def test_the_live_read_runs_the_dbt_models_own_sql(reg: Registry, dataset_id: str) -> None:
    """The SQL in live_models.yml is each dbt model's text rendered with only its relations renamed."""
    compiled = compiled_models_file()["datasets"][dataset_id]
    assert compiled["contract_version"] == reg.get(dataset_id).contract.version
    models = tg.live_model_files(reg, reg.get(dataset_id))
    for model, (path, materialized) in zip(compiled["models"], models, strict=True):
        assert model["dbt_model"] == path.as_posix()
        assert model["materialized"] == materialized
        rendered = _render((REPO / path).read_text(encoding="utf-8"), dataset_id)
        assert [ln for ln in rendered.splitlines() if ln] == [ln for ln in model["sql"].splitlines() if ln]


def test_the_compiled_models_file_is_what_the_contracts_generate(reg: Registry) -> None:
    committed = (REPO / tg.LIVE_MODELS_FILE).read_text(encoding="utf-8")
    assert committed == tg.generate(reg)[tg.LIVE_MODELS_FILE]
    assert compiled_models_file()["provenance_columns"] == list(PROVENANCE)


def test_a_live_model_may_use_only_relations_and_its_config(reg: Registry) -> None:
    ds = reg.get(LIVE[0])
    with pytest.raises(ValueError, match="only source\\(\\), ref\\(\\) and its config line"):
        tg.live_sql(ds, f"select {{{{ var('x') }}}} from {{{{ ref('int_{ds.id}') }}}}")


def test_compiled_differences_names_a_missing_or_changed_model(reg: Registry, tmp_path: Path) -> None:
    files = tg.generate(reg)
    compiled = tmp_path / "compiled" / "health_data_registry"
    for ds in tg.live_only(reg):
        for model, _m in tg.live_model_files(reg, ds):
            sql = files[model].replace(tg.LIVE_CONFIG, "")
            sql = sql.replace(f"{{{{ source('raw', '{ds.id}') }}}}", f'"ci"."raw"."{ds.id}"')
            for ref in ("stg", "int"):
                sql = sql.replace(f"{{{{ ref('{ref}_{ds.id}') }}}}", f'"ci"."main_x"."{ref}_{ds.id}"')
            out = compiled / model.relative_to("transform")
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text(sql.rstrip("\n"), encoding="utf-8")
    assert tg.compiled_differences(reg, tmp_path) == []
    first, last = LIVE[0], LIVE[-1]
    mart = tg.live_model_files(reg, reg.get(first))[-1][0]
    changed = compiled / mart.relative_to("transform")
    changed.write_text(
        changed.read_text(encoding="utf-8").replace("select\n", "select 1 AS x,\n", 1), "utf-8"
    )
    (compiled / "models" / "staging" / f"stg_{last}.sql").unlink()
    differ = tg.compiled_differences(reg, tmp_path)
    assert len(differ) == 2
    assert f"{mart.name}: dbt's compiled SQL differs" in differ[0]
    assert f"stg_{last}.sql: dbt compiled no SQL" in differ[1]


# --------------------------------------------------------------------------------------------- the live read

SNAPSHOT = "live-20261202T000000Z-abcdefabcdef"
SHAS = ["a" * 64, "b" * 64]


def _manifest(reg: Registry, dataset_id: str, rows: int) -> Manifest:
    ds = reg.get(dataset_id)
    return Manifest(
        dataset=dataset_id, snapshot_id=SNAPSHOT, contract_version=ds.contract.version,
        semantic_version=ds.semantic.version, catalog_status=ds.entry.status, retrieved_at="2026-12-02T00:00:00+00:00",
        source_urls=["https://example.gov/view"], raw_sha256=SHAS, row_count=rows, licence="x",
        redistribution=False, partial=False, origin="publisher", notes=["Data from the publisher (synthetic)."],
    )  # fmt: skip


def _engine(reg: Registry, lake: Path, dataset_id: str, records: list[dict[str, Any]]) -> Engine:
    eng = Engine(registry=reg, lake=lake, hub=None, fetch_at_run_time=False)
    eng._live[dataset_id] = LiveTable(
        records=records, manifest=_manifest(reg, dataset_id, len(records)), fetched=time.monotonic()
    )
    return eng


def _relations(con: duckdb.DuckDBPyConnection) -> set[str]:
    rows = con.execute(
        "SELECT table_name FROM duckdb_tables() WHERE NOT internal "
        "UNION SELECT view_name FROM duckdb_views() WHERE NOT internal"
    ).fetchall()
    return {r[0] for r in rows}


@pytest.mark.parametrize("dataset_id", LIVE)
def test_answers_come_from_the_mart_with_flags_meanings_and_provenance(
    reg: Registry, tmp_path: Path, dataset_id: str
) -> None:
    """The table the tools read is the mart its model contract declares, column for column. Every source contract
    column keeps its name (the semantic model reads it), each row carries the read's provenance, and each declared
    status says 'published' exactly where its measure has a number and, under a flag the source contract explains,
    what the flag means."""
    ds = reg.get(dataset_id)
    _path, contract = tg.live_mart(reg, ds)
    props = {str(p["name"]): tg._custom_props(p) for p in tg._mart_properties(contract)}
    records = _records(dataset_id)
    eng = _engine(reg, tmp_path / "lake", dataset_id, records)
    con = eng.connect()
    mart = con.table(dataset_id)
    cols = list(mart.columns)
    assert cols == list(props)
    assert {c.name for c in ds.contract.columns} <= set(cols)
    rows = mart.fetchall()
    assert len(rows) == len(records)  # every row the publisher sent, none dropped or added
    got = [dict(zip(cols, r, strict=True)) for r in rows]
    provenance = {
        name: str(p.get("sourceField")) for name, p in props.items() if p.get("sourceField") in PROVENANCE
    }
    assert sorted(provenance.values()) == sorted(PROVENANCE)
    expected = dict(zip(PROVENANCE, (SNAPSHOT, " ".join(SHAS)), strict=True))
    for name, field in provenance.items():
        assert {r[name] for r in got} == {expected[field]}
    meanings = {c.name: dict(c.flag_codes) for c in ds.contract.columns if c.flag_codes}
    statuses = 0
    for name, p in props.items():
        cases = (p.get(tg.DERIVED_BY) or {}).get("cases") or []
        if not cases or cases[0]["then"] != "published" or cases[0]["when"].get("filled") is not True:
            continue
        statuses += 1
        measure = str(cases[0]["when"]["column"])
        flag = ds.contract.flag_column(measure)
        for r in got:
            assert (r[name] == "published") == (r[measure] is not None)
            if flag is None or r[measure] is not None:
                continue
            code = (r[flag.name] or "").strip()
            if code in meanings.get(flag.name, {}):
                assert r[name] == "not published: " + meanings[flag.name][code]
    assert statuses == sum(1 for c in ds.contract.columns if c.role == "measure")  # one status per measure
    # Only the mart is left: staging, intermediate and the raw records are dropped once it is built.
    assert _relations(con) == {dataset_id}
    assert eng.manifests[dataset_id].quality is not None  # the contract's rules ran on this read


def test_the_fixtures_exercise_a_flagged_empty_measure() -> None:
    """At least one live-only fixture has a measure left empty under a flag the contract explains, so the check
    above judges a meaning and not only 'published'."""
    reg = load_registry(REPO)
    found = False
    for dataset_id in LIVE:
        ds = reg.get(dataset_id)
        for c in ds.contract.columns:
            flag = ds.contract.flag_column(c.name)
            if c.role != "measure" or flag is None or not flag.flag_codes:
                continue
            codes = dict(flag.flag_codes)
            found |= any(not r.get(c.source_field) and (r.get(flag.source_field) or "").strip() in codes
                         for r in _records(dataset_id))  # fmt: skip
    assert found


@pytest.mark.parametrize("dataset_id", LIVE)
def test_the_isolated_child_builds_the_same_mart(reg: Registry, dataset_id: str) -> None:
    from health_data_registry.isolation import Source, build_connection

    ds = reg.get(dataset_id)
    records = _records(dataset_id)
    prov = live_provenance(_manifest(reg, ds.id, len(records)))
    con = build_connection([Source("live", ds.id, ds=ds, records=records, provenance=prov)])
    mart = con.table(dataset_id)
    assert len(mart.fetchall()) == len(records)
    assert set(mart.select("snapshot_id").distinct().fetchall()) == {(prov.snapshot_id,)}


@pytest.mark.parametrize("dataset_id", LIVE)
def test_a_refused_live_read_leaves_nothing_behind(reg: Registry, dataset_id: str) -> None:
    ds = reg.get(dataset_id)
    records = _records(dataset_id)
    required = next(c for c in ds.contract.columns if c.required)
    con = duckdb.connect(":memory:")
    prov = LiveProvenance("live-x", ("a" * 64,))
    with pytest.raises(ValueError, match="empty value"):
        load_live(con, ds, [*records, {**records[0], required.source_field: None}], provenance=prov)
    assert _relations(con) == set()
    with pytest.raises(ValueError, match="carry its provenance"):
        load_live(con, ds, records)


def test_models_compiled_for_another_contract_version_are_refused(reg: Registry) -> None:
    ds = reg.get(LIVE[0])
    older = replace(ds, contract=replace(ds.contract, version=ds.contract.version + "-older"))
    with pytest.raises(
        LiveModelsUnavailable, match=f"compiled for contract version {ds.contract.version}, not"
    ):
        models_for(older)
    missing = replace(ds, entry=ds.entry.model_copy(update={"id": ds.id + "_not_compiled"}))
    with pytest.raises(LiveModelsUnavailable, match="has no compiled models"):
        models_for(missing)


def test_models_compiled_from_another_contract_text_are_refused(reg: Registry) -> None:
    """The same version with another text (a sha256 that differs) is refused: a version is a claim, the hash is
    the fact."""
    ds = reg.get(LIVE[0])
    assert (
        ds.contract_sha256
        and compiled_models_file()["datasets"][ds.id]["contract_sha256"] == ds.contract_sha256
    )
    with pytest.raises(LiveModelsUnavailable, match="another text of its contract"):
        models_for(replace(ds, contract_sha256="0" * 64))


def _patched_file(monkeypatch: pytest.MonkeyPatch, change: Any) -> None:
    import copy

    from health_data_registry import live

    doc = copy.deepcopy(compiled_models_file())
    change(doc)
    monkeypatch.setattr(live, "compiled_models_file", lambda: doc)


def test_a_file_naming_another_raw_relation_is_refused(
    reg: Registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The raw table's name is the code's constant, never a format string read from the file; a file compiled
    against another name is refused rather than run."""
    _patched_file(monkeypatch, lambda doc: doc.update(raw_relation="{id.__class__}"))
    with pytest.raises(LiveModelsUnavailable, match="another raw table"):
        models_for(reg.get(LIVE[0]))


def test_a_third_model_that_is_not_a_mart_is_refused(reg: Registry, monkeypatch: pytest.MonkeyPatch) -> None:
    ds = reg.get(LIVE[0])

    def swap(doc: dict[str, Any]) -> None:
        doc["datasets"][ds.id]["models"][2]["dbt_model"] = f"transform/models/intermediate/int_{ds.id}.sql"

    _patched_file(monkeypatch, swap)
    with pytest.raises(LiveModelsUnavailable, match="not staging, intermediate and mart in order"):
        models_for(ds)


@pytest.mark.parametrize("dataset_id", LIVE[:1])
def test_a_failed_insert_leaves_no_raw_table(
    reg: Registry, monkeypatch: pytest.MonkeyPatch, dataset_id: str
) -> None:
    """If the records can't be inserted, the raw table holding the publisher's rows is dropped all the same."""
    from health_data_registry import live

    real = live._raw_table

    def insert_fails(con: duckdb.DuckDBPyConnection, *args: Any) -> None:
        real(con, *args)
        raise duckdb.ConversionException("a value DuckDB can't bind")

    monkeypatch.setattr(live, "_raw_table", insert_fails)
    con = duckdb.connect(":memory:")
    with pytest.raises(duckdb.ConversionException):
        load_live(
            con, reg.get(dataset_id), _records(dataset_id), provenance=LiveProvenance("live-x", ("a" * 64,))
        )
    assert _relations(con) == set()


def test_a_live_only_source_can_not_declare_its_models_pending(reg: Registry) -> None:
    """A live read answers only from compiled models, so the catalog's way for a source to land without them is
    refused for a live-only source rather than breaking make contracts, the gate and its reads."""
    from pydantic import ValidationError

    from health_data_registry.registry import CatalogEntry

    doc = reg.get(LIVE[0]).entry.model_dump(exclude_none=True)
    pending = {"status": "pending", "tracked_in": "#283", "reason": "on its way"}
    with pytest.raises(ValidationError, match="can't declare dbt_models pending or exempt"):
        CatalogEntry.model_validate({**doc, "dbt_models": pending})


def test_live_provenance_refuses_its_two_parts_swapped() -> None:
    """The snapshot id and the raw sha256s are not interchangeable strings: a swap is refused, never written."""
    sha = "b" * 64
    assert LiveProvenance("live-x", (sha, sha)).row_values() == ("live-x", f"{sha} {sha}")
    with pytest.raises(ValueError, match="snapshot id"):
        LiveProvenance(sha, ("live-x",))
    with pytest.raises(ValueError, match="raw sha256s"):
        LiveProvenance("live-x", ("live-x",))
    with pytest.raises(ValueError, match="raw sha256s"):
        LiveProvenance("live-x", ())


# --------------------------------------------------------------------------------------------- nothing on disk

_WRITE_FLAGS = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_APPEND | os.O_TRUNC
_WATCHING: list[list[str]] = []


def _audit(event: str, args: tuple[Any, ...]) -> None:
    if not _WATCHING:
        return
    if event == "open":
        path, mode, flags = args
        writes = (isinstance(mode, str) and any(m in mode for m in "wax+")) or (
            isinstance(flags, int) and bool(flags & _WRITE_FLAGS)
        )
        if writes and "__pycache__" not in str(path):
            _WATCHING[-1].append(f"open {path} {mode or flags}")
    elif event in (
        "os.mkdir",
        "os.rename",
        "os.remove",
        "os.link",
        "os.symlink",
        "shutil.copyfile",
        "os.truncate",
    ):
        _WATCHING[-1].append(f"{event} {args[0]}")


sys.addaudithook(_audit)  # audit hooks can't be removed: it records only while a test watches


@contextmanager
def _no_writes() -> Iterator[list[str]]:
    seen: list[str] = []
    _WATCHING.append(seen)
    try:
        yield seen
    finally:
        _WATCHING.pop()


def _files(*roots: Path) -> dict[str, int]:
    return {str(p): p.stat().st_size for r in roots if r.exists() for p in r.rglob("*")}


@pytest.mark.parametrize("dataset_id", LIVE)
def test_a_live_read_writes_nothing(
    reg: Registry, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, dataset_id: str
) -> None:
    """Fails if a live read writes any file: Python's own writes are audited, the working folder, the lake and
    the cache are compared before and after, and every DuckDB database is in memory with no spill allowed."""
    records = _records(dataset_id)
    work, lake, cache = tmp_path / "work", tmp_path / "lake", tmp_path / "cache"
    for d in (work, lake, cache):
        d.mkdir()
    monkeypatch.chdir(work)
    monkeypatch.setenv("HDR_LAKE", str(lake))
    eng = _engine(reg, lake, dataset_id, records)
    eng.cache = cache
    before = _files(work, lake, cache)
    with _no_writes() as writes:
        con = eng.connect()
        rows = (len(con.table(dataset_id).fetchall()),)
        paths = con.execute("SELECT path FROM duckdb_databases() WHERE NOT internal").fetchall()
        spill = con.execute("SELECT current_setting('max_temp_directory_size')").fetchone()
    assert rows == (len(records),)
    assert writes == []
    assert _files(work, lake, cache) == before
    assert all(p[0] in (None, "") for p in paths), paths
    assert spill is not None and str(spill[0]).replace(" ", "").upper() in ("0B", "0BYTES", "0.0B", "0")


def test_the_audit_catches_a_write(tmp_path: Path) -> None:
    """The watch itself works: a write during it is recorded."""
    with _no_writes() as writes:
        (tmp_path / "x.txt").write_text("x", encoding="utf-8")
    assert writes and "x.txt" in writes[0]
