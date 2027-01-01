"""Live-only sources have staging, intermediate and mart models, run in memory on each live read and never stored.

The maintainer's decision of 2 Dec 2026 (ADR 0009's note): `make contracts` generates the same layers for the
live-only sources (licence redistribution: false, read live) as for stored ones, disabled on the lake, and compiles
their SQL once into live_models.yml. On a live read the server runs that SQL in an in-memory DuckDB, staging, then
intermediate, then the mart, and answers from the mart. These tests use synthetic records only (hard rule 5).
"""

from __future__ import annotations

import functools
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
import pytest
import yaml

from health_data_registry import transform_gen as tg
from health_data_registry.dbt_raw import PROVENANCE
from health_data_registry.live import (
    LiveModelsUnavailable,
    LiveProvenance,
    LiveTable,
    compiled_models,
    compiled_models_file,
    live_provenance,
    load_live,
    models_for,
)
from health_data_registry.query import Engine
from health_data_registry.registry import Registry, load_registry, load_yaml
from health_data_registry.release_gate import expected_from
from health_data_registry.store import Manifest
from tests.model_sql_helpers import render

REPO = Path(__file__).resolve().parents[1]
FIXTURES = REPO / "tests" / "fixtures" / "transform" / "raw_records"
# Which sources run their models in memory comes from the catalog alone: a licence that forbids redistribution, and
# either no private store (read live) or a private store of records (private_store: records, CatalogEntry
# .models_in_memory). No dataset id is written here.
LIVE_TIERS = {
    ds.id: ds.entry.tier
    for ds in load_registry(REPO)
    if not ds.entry.licence.redistribution and ds.entry.models_in_memory
}
LIVE = tuple(sorted(LIVE_TIERS))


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


@pytest.fixture(scope="module")
def live_layer_files(reg: Registry) -> dict[Path, str]:
    """All source cases read the same generated SQL and schemas."""
    return tg.generate(reg)


@pytest.fixture(scope="module")
def raw_live_flags(live_layer_files: dict[Path, str]) -> dict[str, bool]:
    tables = load_yaml(live_layer_files[tg.SOURCES_FILE])["sources"][0]["tables"]
    return {t["name"]: t["meta"]["live_only"] for t in tables}


@pytest.mark.parametrize("dataset_id", LIVE)
def test_each_live_only_source_has_three_layers_off_on_the_lake(
    reg: Registry, dataset_id: str, live_layer_files: dict[Path, str], raw_live_flags: dict[str, bool]
) -> None:
    files = live_layer_files
    ds = reg.get(dataset_id)
    models = tg.live_model_files(reg, ds, _contracts())
    assert [p.parent.name for p, _m in models] == ["staging", "intermediate", "marts"]
    for path, materialized in models:
        assert (
            tg.LIVE_CONFIG + "\n" in files[path]
        )  # disabled unless the var says so: never built on the lake
        (model,) = load_yaml(files[path.with_suffix(".yml")])["models"]
        assert tg.LIVE_TAG in model["config"]["tags"]
        assert model["config"].get("materialized", materialized) == materialized
    # The mart is generated from its model contract, reading int_<id> (contracts/models).
    _contract_path, mart = tg.live_mart(reg, ds, _contracts())
    assert tg.mart_source(mart) == dataset_id
    assert f"{{{{ ref('int_{dataset_id}') }}}}" in files[models[-1][0]]
    assert raw_live_flags[dataset_id] is True
    assert all(raw_live_flags[ds.id] is False for ds in tg.stored(reg))  # written on every source


def test_stored_models_are_not_tagged_live_only(reg: Registry) -> None:
    files = tg.generate(reg)
    for ds in tg.stored(reg):
        assert tg.LIVE_CONFIG not in files[tg.STAGING_DIR / f"stg_{ds.id}.sql"]
        assert tg.LIVE_CONFIG not in files[tg.INTERMEDIATE_DIR / f"int_{ds.id}.sql"]


def test_the_release_gate_never_expects_a_live_only_model_from_the_lake(reg: Registry) -> None:
    expected = expected_from(reg)
    assert not expected.models & tg.live_model_names(reg)
    assert {f"stg_{ds.id}" for ds in tg.stored(reg)} <= expected.models
    assert not any(name.startswith(LIVE) for name in expected.tests)


def test_every_model_a_lake_build_leaves_off_is_tagged_live_only(reg: Registry) -> None:
    """The gate excuses a disabled model's tests only when the model carries the tag, so every model the live var
    turns off needs it, the hand-written marts over stored reads too, and is named by live_model_names."""
    off = {
        p.stem: p
        for p in (reg.root / "transform" / "models").rglob("*.sql")
        if tg.LIVE_CONFIG in p.read_text(encoding="utf-8")
    }
    assert set(off) == tg.live_model_names(reg)
    for name, path in off.items():
        model = load_yaml(path.with_suffix(".yml").read_text(encoding="utf-8"))["models"][0]
        assert tg.LIVE_TAG in model["config"]["tags"], name


def _live_columns(contract: Any, props: Any) -> list[str]:
    """The mart's columns as a live read holds them: a generated place_key is the dbt build's alone, since the
    live read has no dim_place."""
    return [name for name in props if name != "place_key" or not tg.generated_key(contract)]


def _render(text: str, dataset_id: str) -> str:
    """The dbt model as Jinja renders it, with source() and ref() naming the in-memory relations and the var on, as
    dbt's compile does (make transform checks dbt's own compiled SQL the same way)."""
    return render(
        text, ref=lambda name: f'"{name}"', source=f'"_live_raw_{dataset_id}"', variables={tg.LIVE_VAR: True}
    )


@pytest.mark.parametrize("dataset_id", LIVE)
def test_the_live_read_runs_the_dbt_models_own_sql(reg: Registry, dataset_id: str) -> None:
    """The SQL in live_models.yml is each dbt model's text rendered with only its relations renamed."""
    compiled = compiled_models_file()["datasets"][dataset_id]
    assert compiled["contract_version"] == reg.get(dataset_id).contract.version
    models = tg.live_model_files(reg, reg.get(dataset_id), _contracts())
    for model, (path, materialized) in zip(compiled["models"], models, strict=True):
        assert model["dbt_model"] == path.as_posix()
        assert model["materialized"] == materialized
        text = (REPO / path).read_text(encoding="utf-8")
        if path.parent.name == "marts":
            text = _without_the_key(reg, dataset_id, text)
        rendered = _render(text, dataset_id)
        assert [ln for ln in rendered.splitlines() if ln] == [ln for ln in model["sql"].splitlines() if ln]


@functools.cache
def _contracts() -> list[tuple[Path, Any]]:
    """The repo's model contracts, parsed once: parsing them for each source took most of these tests' time."""
    return tg.model_contracts(REPO)


def _without_the_key(reg: Registry, dataset_id: str, committed: str) -> str:
    """The live mart's text, after checking that the dbt mart differs from it only by place_key: the same select
    lines in the same order, plus the key's own column and join. The live read has no dim_place, so it runs none
    of the join, and no answer changes."""
    path, mart = tg.live_mart(reg, reg.get(dataset_id), _contracts())
    live, dbt = (
        tg._with_live_config(tg.mart_sql(mart, str(path), reg, keyed=keyed)) for keyed in (False, True)
    )
    assert committed == dbt

    def columns(sql: str) -> list[str]:
        lines = [ln.rstrip(",") for ln in sql.splitlines() if ln.startswith("  ") and ' as "' in ln]
        return [ln for ln in lines if not ln.endswith(' as "place_key"') or not tg.generated_key(mart)]

    assert columns(dbt) == columns(live)
    return live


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
    contracts = _contracts()
    for ds in tg.live_only(reg):
        for model, _m in tg.live_model_files(reg, ds, contracts):
            sql = files[model].replace(tg.LIVE_CONFIG, "")
            sql = sql.replace(f"{{{{ source('raw', '{ds.id}') }}}}", f'"ci"."raw"."{ds.id}"')
            for ref in ("stg", "int"):
                sql = sql.replace(f"{{{{ ref('{ref}_{ds.id}') }}}}", f'"ci"."main_x"."{ref}_{ds.id}"')
            for name in (tg.place_key_model_name(ds), "dim_place"):
                sql = sql.replace(f"{{{{ ref('{name}') }}}}", f'"ci"."main_y"."{name}"')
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


def _rows_per_record(ds: Any) -> int:
    """How many staged (and so mart) rows one raw record makes: the source's staging steps' declared cardinality."""
    from health_data_registry.staging import staged_source

    return staged_source(ds.entry, "raw", None)[2]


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
    manifest = _manifest(reg, dataset_id, len(records))
    if reg.get(dataset_id).entry.tier == "private":  # a private store already read: its rows held in memory
        eng._private[dataset_id] = (records, manifest)
    else:
        eng._live[dataset_id] = LiveTable(records=records, manifest=manifest, fetched=time.monotonic())
    return eng


def _relations(con: duckdb.DuckDBPyConnection) -> set[str]:
    rows = con.execute(
        "SELECT table_name FROM duckdb_tables() WHERE NOT internal "
        "UNION SELECT view_name FROM duckdb_views() WHERE NOT internal"
    ).fetchall()
    # `_rows_<id>` is the storage behind a held table's view (isolation.load_table), never a relation a query names.
    return {r[0] for r in rows if not r[0].startswith("_rows_")}


@pytest.mark.parametrize("dataset_id", LIVE)
def test_answers_come_from_the_mart_with_flags_meanings_and_provenance(
    reg: Registry, tmp_path: Path, dataset_id: str
) -> None:
    """The table the tools read is the mart its model contract declares, column for column. Every source contract
    column keeps its name (the semantic model reads it), each row carries the read's provenance, and each declared
    status says 'published' exactly where its measure has a number and, under a flag the source contract explains,
    what the flag means."""
    ds = reg.get(dataset_id)
    _path, contract = tg.live_mart(reg, ds, _contracts())
    props = {str(p["name"]): tg._custom_props(p) for p in tg._mart_properties(contract)}
    records = _records(dataset_id)
    eng = _engine(reg, tmp_path / "lake", dataset_id, records)
    con = eng.connect()
    mart = con.table(dataset_id)
    cols = list(mart.columns)
    # A generated place_key is the dbt build's alone (transform_gen.generated_key): the live read has no dim_place.
    assert cols == _live_columns(contract, props)
    assert {c.name for c in ds.contract.columns} <= set(cols)
    rows = mart.fetchall()
    # every row the publisher sent, none dropped or added: one mart row per record and declared staging row (a pivot
    # makes one per year)
    assert len(rows) == len(records) * _rows_per_record(ds)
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
                # The status quotes the contract's meaning for the code: 'not published: ' for a figure withheld, or
                # a contract's own wording for a code that is a published figure (MDHHS's dash, its zero).
                assert r[name].endswith(": " + meanings[flag.name][code])
    assert statuses == sum(1 for c in ds.contract.columns if c.role == "measure")  # one status per measure
    # Only the mart is left: staging, intermediate and the raw records are dropped once it is built.
    assert _relations(con) == {dataset_id}
    assert eng.manifests[dataset_id].quality is not None  # the contract's rules ran on this read


def test_the_fixtures_exercise_a_flagged_empty_measure(reg: Registry) -> None:
    """At least one live-only fixture has a measure left empty under a flag the contract explains, so the check
    above judges a meaning and not only 'published'."""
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
def test_the_isolated_child_holds_the_same_mart(reg: Registry, dataset_id: str) -> None:
    """The child is handed the mart the parent built and checked, with the same columns, types and values."""
    from health_data_registry.isolation import Source, build_connection, read_table

    ds = reg.get(dataset_id)
    records = _records(dataset_id)
    prov = live_provenance(_manifest(reg, ds.id, len(records)))
    parent = duckdb.connect(":memory:")
    load_live(parent, ds, records, provenance=prov)
    con = build_connection([Source("table", ds.id, table=read_table(parent, ds.id))])

    def held(c: duckdb.DuckDBPyConnection) -> tuple[list[tuple[str, str]], str]:
        columns = [(r[0], r[1]) for r in c.execute(f'DESCRIBE "{dataset_id}"').fetchall()]
        return columns, repr(c.table(dataset_id).fetchall())

    assert held(con) == held(parent)
    mart = con.table(dataset_id)
    assert len(mart.fetchall()) == len(records) * _rows_per_record(ds)
    assert set(mart.select("snapshot_id").distinct().fetchall()) == {(prov.snapshot_id,)}


@pytest.mark.parametrize("dataset_id", LIVE)
def test_a_live_read_keeps_and_flags_a_row_with_an_empty_required_value(
    reg: Registry, dataset_id: str
) -> None:
    ds = reg.get(dataset_id)
    records = _records(dataset_id)
    required = next(c for c in ds.contract.columns if c.required)
    con = duckdb.connect(":memory:")
    prov = LiveProvenance("live-x", ("a" * 64,))
    staged = load_live(con, ds, [*records, {**records[0], required.source_field: None}], provenance=prov)
    assert any(p[0] == required.name for p in staged.staging.problems)
    with pytest.raises(ValueError, match="carry its provenance"):
        load_live(duckdb.connect(":memory:"), ds, records)


def test_a_row_duckdb_cannot_bind_leaves_no_raw_table(reg: Registry) -> None:
    """The insert runs inside the try whose finally drops the raw table, so a failed insert leaves none of the
    publisher's rows in the shared in-memory connection. A value that isn't text or NULL is refused by the insert
    itself (live._insert), after the raw table exists, before a VARCHAR list could recast it."""
    ds = reg.get(LIVE[0])
    records = _records(ds.id)
    con = duckdb.connect(":memory:")
    field = next(iter(records[0]))
    with pytest.raises(ValueError, match="text or NULL"):
        load_live(
            con,
            ds,
            [*records, {**records[0], field: object()}],
            provenance=LiveProvenance("live-x", ("a" * 64,)),
        )
    assert _relations(con) == set()


def test_compiled_models_must_end_in_the_sources_own_mart(
    reg: Registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    from health_data_registry import live

    ds = reg.get(LIVE[0])
    doc = json.loads(json.dumps(compiled_models_file()))
    doc["datasets"][ds.id]["models"][2]["name"] = "fct_something_else"
    monkeypatch.setattr(live, "compiled_models_file", lambda: doc)
    with pytest.raises(LiveModelsUnavailable, match="not staging, intermediate and mart in order"):
        models_for(ds)


def test_compiled_models_reading_another_raw_table_are_refused(
    reg: Registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    """raw_relation is checked against the code's constant, never used as a format string from the data file."""
    from health_data_registry import live

    assert live.LIVE_RAW == tg.LIVE_RAW
    ds = reg.get(LIVE[0])
    doc = {**compiled_models_file(), "raw_relation": "{id.__class__}"}
    monkeypatch.setattr(live, "compiled_models_file", lambda: doc)
    with pytest.raises(LiveModelsUnavailable, match="another raw table"):
        load_live(
            duckdb.connect(":memory:"), ds, _records(ds.id), provenance=LiveProvenance("live-x", ("a" * 64,))
        )


def test_no_model_on_the_lake_reads_a_live_only_model(reg: Registry) -> None:
    """With the var off (a refresh's build), every model that refs a live-only source's model is off too: a model
    left on would fail to compile on the lake, or hold every release. This is the lake configuration, which
    make transform (var on) never exercises."""
    files = tg.generate(reg)
    hand_written = {
        p.relative_to(REPO): p.read_text(encoding="utf-8")
        for p in (REPO / "transform" / "models").rglob("*.sql")
    }
    live_refs = [f"ref('{layer}_{ds.id}')" for ds in tg.live_only(reg) for layer in ("stg", "int")]
    for path, text in {**hand_written, **files}.items():
        if path.suffix == ".sql" and any(r in text for r in live_refs):
            gated = "{% if var('live_only_models', false) %}" in text
            assert tg.LIVE_CONFIG in text or gated, f"{path} reads a live-only model but is on on the lake"
    assert tg.live_model_names(reg) >= {
        f"{p}_{ds.id}" for ds in tg.live_only(reg) for p in ("stg", "int", "fct")
    }


def test_a_live_only_source_cannot_declare_dbt_models(reg: Registry) -> None:
    """A live-only source is read only through its models, so 'pending' or 'exempt' would leave it unreadable."""
    from pydantic import ValidationError

    from health_data_registry.registry import CatalogEntry

    entry = reg.get(LIVE[0]).entry.model_dump(mode="json", exclude_none=True)
    entry["dbt_models"] = {"status": "exempt", "reason": "never"}
    with pytest.raises(ValidationError, match="can't declare dbt_models exempt"):
        CatalogEntry.model_validate(entry)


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
    """The version alone can't tell two texts apart: the exact source and mart contract texts are tied by sha256
    (#505), so a deploy assembled without regenerating never serves SQL made from other contract texts."""
    ds = reg.get(LIVE[0])
    assert models_for(ds)
    for edited in (replace(ds, contract_sha256="0" * 64), replace(ds, contract_sha256="")):
        with pytest.raises(
            LiveModelsUnavailable, match="another text of its contract than the one installed"
        ):
            models_for(edited)
    for edited in (replace(ds, mart_contract_sha256="0" * 64), replace(ds, mart_contract_sha256="")):
        with pytest.raises(LiveModelsUnavailable, match="another text of its answer table's contract"):
            models_for(edited)


@pytest.mark.parametrize("dataset_id", LIVE)
def test_the_compiled_models_name_the_exact_contract_texts(reg: Registry, dataset_id: str) -> None:
    """make contracts writes the sha256 of both texts; the generated-files check keeps them current."""
    import hashlib

    ds = reg.get(dataset_id)
    found = compiled_models()[dataset_id]
    source = hashlib.sha256((REPO / ds.entry.contract).read_bytes()).hexdigest()
    mart_path, _mart = tg.live_mart(reg, ds, _contracts())
    mart = hashlib.sha256((REPO / mart_path).read_bytes()).hexdigest()
    assert found["contract_sha256"] == source == ds.contract_sha256
    assert found["mart_contract"] == mart_path.as_posix() == f"contracts/models/fct_{dataset_id}.odcs.yaml"
    assert found["mart_contract_sha256"] == mart == ds.mart_contract_sha256


def _stale(monkeypatch: pytest.MonkeyPatch, dataset_id: str, key: str = "mart_contract_sha256") -> None:
    """The compiled models as a deploy that didn't regenerate them would hold them."""
    from health_data_registry import live

    doc = json.loads(json.dumps(compiled_models_file()))
    doc["datasets"][dataset_id][key] = "0" * 64
    monkeypatch.setattr(live, "compiled_models_file", lambda: doc)


# One source of each kind whose models run in memory: read live, and from a private store of records.
ONE_OF_EACH = tuple(next(i for i in LIVE if LIVE_TIERS[i] == tier) for tier in ("live", "private"))


@pytest.mark.parametrize("dataset_id", ONE_OF_EACH)
def test_a_stale_compiled_model_is_refused_in_plain_words(
    reg: Registry, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, dataset_id: str
) -> None:
    from health_data_registry.query import QueryRefused

    ds = reg.get(dataset_id)
    records = _records(ds.id)
    _stale(monkeypatch, ds.id)
    eng = _engine(reg, tmp_path / "lake", ds.id, records)
    eng.connect()  # the rows are already held: the models refuse them here
    with pytest.raises(QueryRefused) as e:
        eng.manifest(ds.id)
    assert e.value.code == "live_models_stale"
    assert "were not made from the contract installed for it" in str(e.value)
    assert "Other sources are not affected" in str(e.value)
    assert "sha256" not in str(e.value) and "make contracts" not in str(e.value)
    # get_provenance would meet the same refusal, so the next step gives the publisher's page itself.
    assert ds.entry.source.landing_url in e.value.next_step and "Something's wrong" in e.value.next_step
    assert "get_provenance" not in e.value.next_step


@pytest.mark.parametrize("dataset_id", ONE_OF_EACH)
def test_a_stale_compiled_model_is_refused_before_anything_is_read(
    reg: Registry, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, dataset_id: str
) -> None:
    from health_data_registry import live, private
    from health_data_registry.query import QueryRefused

    read: list[str] = []
    monkeypatch.setattr(live, "fetch_live", lambda ds, *a, **k: read.append(ds.id))
    monkeypatch.setattr(private, "read_rows", lambda _lake, ds: read.append(ds.id))
    _stale(monkeypatch, dataset_id)
    eng = Engine(registry=reg, lake=tmp_path, hub=None, fetch_at_run_time=True)
    for _ in range(2):
        with pytest.raises(QueryRefused) as e:
            eng.manifest(dataset_id)
        assert e.value.code == "live_models_stale"
    assert read == []


def test_models_compiled_with_other_staging_steps_are_refused(reg: Registry) -> None:
    """The staging SQL also comes from the catalog entry's staging extensions, so they are tied too."""
    from health_data_registry.staging import staging_steps_sha256

    ds = next(
        reg.get(i) for i in LIVE if any(u.hook == "staging" for u in reg.get(i).entry.source.extensions)
    )
    assert compiled_models()[ds.id]["staging_steps_sha256"] == staging_steps_sha256(ds.entry)
    kept = [u for u in ds.entry.source.extensions if u.hook != "staging"]
    source = ds.entry.source.model_copy(update={"extensions": kept})
    with pytest.raises(LiveModelsUnavailable, match="other staging steps"):
        models_for(replace(ds, entry=ds.entry.model_copy(update={"source": source})))


def test_a_checkout_keeps_the_contract_texts_bytes() -> None:
    """Contracts are named by their bytes' sha256, so a CRLF checkout would refuse every one."""
    lines = (REPO / ".gitattributes").read_text(encoding="utf-8").splitlines()
    assert "contracts/** text eol=lf" in lines
    assert not any(b"\r\n" in p.read_bytes() for p in (REPO / "contracts").rglob("*.yaml"))


def test_a_live_reads_provenance_is_typed_and_carries_every_raw_sha256(reg: Registry) -> None:
    """A snapshot id and the raw sha256s are two named fields (#506): swapped, or a sha256 that isn't one, they are
    refused before any row carries them; joined in one place, as a stored load's rows carry them."""
    from health_data_registry import dbt_raw, live

    prov = live_provenance(_manifest(reg, LIVE[0], 1))
    assert prov == LiveProvenance(SNAPSHOT, tuple(SHAS))
    assert prov.columns() == {"_snapshot_id": SNAPSHOT, "_raw_sha256": " ".join(SHAS)}
    assert (live.SNAPSHOT_COLUMN, live.SHA256_COLUMN) == dbt_raw.PROVENANCE
    assert list(compiled_models_file()["provenance_columns"]) == list(dbt_raw.PROVENANCE)
    with pytest.raises(ValueError, match="not a sha256"):
        LiveProvenance(SHAS[0], (SNAPSHOT,))  # swapped: the sha256 can't pass as a snapshot id
    with pytest.raises(ValueError, match="by its sha256"):
        LiveProvenance(SNAPSHOT, (" ".join(SHAS),))  # already joined
    one: Any = SHAS[0]  # a str, not a tuple of them
    with pytest.raises(ValueError, match="by its sha256"):
        LiveProvenance(SNAPSHOT, one)
    with pytest.raises(ValueError, match="names its snapshot id"):
        LiveProvenance(" ", tuple(SHAS))
    with pytest.raises(ValueError, match="by its sha256"):
        LiveProvenance(SNAPSHOT, ())  # no hash at all would leave every row's blank (hard rule 8)


def test_compiled_models_with_other_provenance_columns_are_refused(
    reg: Registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    from health_data_registry import live

    ds = reg.get(LIVE[0])
    doc = {**compiled_models_file(), "provenance_columns": ["_raw_sha256", "_other"]}
    monkeypatch.setattr(live, "compiled_models_file", lambda: doc)
    with pytest.raises(LiveModelsUnavailable, match="other provenance columns"):
        load_live(
            duckdb.connect(":memory:"),
            ds,
            _records(ds.id),
            provenance=live_provenance(_manifest(reg, ds.id, 1)),
        )


# ------------------------------------------------------------------------------------------- the mart's own checks


def _mart(dataset_id: str) -> dict[str, Any]:
    return dict(compiled_models()[dataset_id]["models"][2])


@pytest.mark.parametrize("dataset_id", LIVE)
def test_the_live_read_carries_every_test_dbt_runs_on_the_mart(reg: Registry, dataset_id: str) -> None:
    """The checks the live read runs are read from the mart's generated schema, the one dbt tests, so the two
    can't list different checks: the row count against intermediate, each enforced not-null column, each
    declared status's accepted values and the warnings. One check is the live read's own: not-null on a derived
    place_key, which the live read fills on every row and dbt's build may leave empty (no dim_place live)."""
    path, _contract = tg.live_mart(reg, reg.get(dataset_id), _contracts())
    yml = (REPO / "transform" / "models" / tg.model_layer(_contract) / f"{_contract.id}.yml").read_text()
    # A generated place_key is in dbt's mart alone, so its checks are dbt's alone (transform_gen.generated_key).
    dbt_only = {"place_key"} if tg.generated_key(_contract) else set()
    checks = [c for c in tg.mart_checks(yml) if c.get("column") not in dbt_only]
    own = tg._live_key_checks(_contract)
    assert _mart(dataset_id)["checks"] == checks + own
    checks += own
    doc = load_yaml(yml)["models"][0]
    not_null = [
        c["name"]
        for c in doc["columns"]
        if c["name"] not in dbt_only
        and (
            {"type": "not_null"} in (c.get("constraints") or [])
            or any("not_null" in test for test in c.get("data_tests") or [])
        )
    ] + [c["column"] for c in own]
    assert [c["column"] for c in checks if c["test"] == "not_null"] == not_null
    assert [c["id"] for c in checks if c["test"] == "rows_match"] == [
        f"{_contract.id}_rows_match_int_{dataset_id}"
    ]


def test_any_live_mart_carries_a_status_check() -> None:
    """At least one live mart declares a status with fixed labels, so accepted_values is exercised."""
    assert any(c["test"] == "accepted_values" for ds in LIVE for c in _mart(ds)["checks"])


def test_a_mart_test_the_live_read_cannot_run_stops_make_contracts() -> None:
    """A new kind of mart test is never left unrun on the live read (hard rule 2): the generator refuses it."""
    yml = yaml.safe_dump(
        {
            "models": [
                {"name": "fct_x", "data_tests": [{"unique_combination": {"name": "fct_x_u"}}], "columns": []}
            ]
        }
    )
    with pytest.raises(ValueError, match="can't run its data test 'unique_combination'"):
        tg.mart_checks(yml)
    no_rows = yaml.safe_dump({"models": [{"name": "fct_x", "columns": [{"name": "a"}]}]})
    with pytest.raises(ValueError, match="needs its row-count test"):
        tg.mart_checks(no_rows)
    unique = yaml.safe_dump(
        {"models": [{"name": "fct_x", "columns": [{"name": "a", "constraints": [{"type": "unique"}]}]}]}
    )
    with pytest.raises(ValueError, match="can't check a 'unique' constraint"):
        tg.mart_checks(unique)


@pytest.mark.parametrize(
    ("test", "message"),
    [
        # A config or argument dbt honours but the live read doesn't apply: the two would check different things.
        ({"not_all_empty": {"name": "t", "config": {"severity": "warn", "where": "x > 0"}}}, "sets where"),
        ({"not_all_empty": {"name": "t", "config": {"error_if": ">10"}}}, "sets error_if"),
        ({"accepted_values": {"name": "t", "arguments": {"values": ["'a'"], "quote": False, "x": 1}}}, "sets x"),
        ({"not_all_empty": {"name": "t", "meta": {}}}, "sets meta"),
        # The code-list form (a where config) stops make contracts until the live read runs it as dbt does.
        ({"accepted_values": {"name": "t", "arguments": {"values": ["a"]}, "config": {"where": "a <> ''"}}}, "sets where"),
        ({"accepted_values": {"name": "t", "arguments": {"quote": False}}}, "lists no values"),
        ({"accepted_values": {"name": "t", "arguments": {"values": ["a"]}}}, "in this form"),
    ],
)  # fmt: skip
def test_a_mart_test_the_live_read_would_run_differently_stops_make_contracts(
    test: Any, message: str
) -> None:
    rows = {"dbt_expectations.expect_table_row_count_to_equal_other_table": {
        "name": "r", "arguments": {"compare_model": "ref('int_x')"}}}  # fmt: skip
    yml = yaml.safe_dump(
        {
            "models": [
                {"name": "fct_x", "data_tests": [rows], "columns": [{"name": "a", "data_tests": [test]}]}
            ]
        }
    )
    with pytest.raises(ValueError, match=message):
        tg.mart_checks(yml)


@pytest.mark.parametrize("dataset_id", LIVE)
def test_every_mart_check_runs_and_passes_on_the_fixture(
    reg: Registry, tmp_path: Path, dataset_id: str
) -> None:
    eng = _engine(reg, tmp_path / "lake", dataset_id, _records(dataset_id))
    eng.connect()
    quality = eng.manifests[dataset_id].quality
    ids = [c["id"] for c in _mart(dataset_id)["checks"]]
    assert set(ids) <= set(
        quality["expected_checks"]
    )  # a missing result would keep the source from answering
    got = {r["test"]: r for r in quality["results"]}
    assert all(got[i]["status"] == "pass" for i in ids), [got[i] for i in ids if got[i]["status"] != "pass"]
    assert not quality["rule_errors"]


def _patched(monkeypatch: pytest.MonkeyPatch, dataset_id: str, **mart: Any) -> None:
    from health_data_registry import live

    doc = json.loads(json.dumps(compiled_models_file()))
    doc["datasets"][dataset_id]["models"][2].update(mart)
    monkeypatch.setattr(live, "compiled_models_file", lambda: doc)


def test_a_failed_mart_check_is_a_caveat_beside_the_answer(
    reg: Registry, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A mart that drops a row fails its row-count check: the answer is still given, with a plain-words caveat,
    never refused or silently short (hard rule 2)."""
    dataset_id = LIVE[0]
    mart = _mart(dataset_id)
    _patched(monkeypatch, dataset_id, sql=mart["sql"].rstrip("\n") + "\nlimit 1\n")
    records = _records(dataset_id)
    assert len(records) > 1
    eng = _engine(reg, tmp_path / "lake", dataset_id, records)
    con = eng.connect()
    assert con.table(dataset_id).fetchall()  # answered
    m = eng.manifests[dataset_id]
    rows = next(r for r in m.quality["results"] if r["test"].endswith(f"_rows_match_int_{dataset_id}"))
    assert rows["status"] == "fail" and rows["observed"] == len(records) - 1
    assert any(
        n.startswith(
            "A data check on this source failed: Rows the answer table has more or fewer than the publisher sent "
            f"(after staging) (it should equal 0; this copy measured {len(records) - 1})"
        )
        for n in m.notes
    )


def test_a_status_outside_its_declared_labels_is_a_caveat(
    reg: Registry, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dataset_id, check = next(
        (ds, c) for ds in LIVE for c in _mart(ds)["checks"] if c["test"] == "accepted_values"
    )
    mart = _mart(dataset_id)
    col = check["column"]
    odd = mart["sql"].replace(f' as "{col}",', f' as "{col}_was",\n  \'an undeclared label\' as "{col}",', 1)
    assert odd != mart["sql"]
    # The mart now has one more column; the check still finds the declared column by name.
    _patched(monkeypatch, dataset_id, sql=odd)
    eng = _engine(reg, tmp_path / "lake", dataset_id, _records(dataset_id))
    eng.connect()
    m = eng.manifests[dataset_id]
    got = next(r for r in m.quality["results"] if r["test"] == check["id"])
    assert got["status"] == "fail" and got["rows_affected"] == len(_records(dataset_id))
    assert any(f"value in {col} that the source's contract does not declare" in n for n in m.notes)


def test_a_mart_check_that_cannot_run_keeps_the_source_from_answering(
    reg: Registry, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A check that never ran blocks (hard rule 2, #222): the source gives no numbers this time, in plain words."""
    dataset_id = LIVE[0]
    checks = [*_mart(dataset_id)["checks"], {"id": "fct_x_gone_not_null", "severity": "error",
                                              "test": "not_null", "column": "no_such_column"}]  # fmt: skip
    _patched(monkeypatch, dataset_id, checks=checks)
    eng = _engine(reg, tmp_path / "lake", dataset_id, _records(dataset_id))
    con = eng.connect()
    assert dataset_id not in eng.manifests
    assert "not all of its data checks could run" in eng._unchecked[dataset_id]
    assert dataset_id not in _relations(con)


@pytest.mark.parametrize(
    ("check", "match"),
    [
        (
            {"id": "x", "severity": "error", "test": "rows_match", "compare": "some_other_table"},
            "compares with",
        ),
        ({"id": "x", "severity": "error", "test": "unique"}, "can't run its data check 'unique'"),
        (
            {"id": "x", "severity": "error", "test": "accepted_values", "column": "a", "values": []},
            "lists none",
        ),
        ({"id": "x", "severity": "warn", "test": "one_row_per_key", "columns": []}, "names no columns"),
        ({"id": "", "severity": "error", "test": "not_null", "column": "a"}, "needs a name"),
        ({"id": "x", "severity": "info", "test": "not_null", "column": "a"}, "error or warn severity"),
    ],
)
def test_a_malformed_mart_check_refuses_the_live_read(check: dict[str, Any], match: str) -> None:
    from health_data_registry.live import mart_rules

    with pytest.raises(LiveModelsUnavailable, match=match):
        mart_rules({"name": "fct_x", "checks": [check]}, "int_x")


def test_one_row_per_key_counts_repeated_keys() -> None:
    from health_data_registry.live import mart_rules
    from health_data_registry.quality import run_rules

    con = duckdb.connect(":memory:")
    con.execute("CREATE TABLE fct_x AS SELECT * FROM (VALUES (1, 'a'), (1, 'a'), (2, NULL)) AS t(k, \"v\")")
    con.execute("CREATE TABLE int_x AS SELECT 1")
    checks = [
        {"id": "key", "severity": "warn", "test": "one_row_per_key", "columns": ["k"]},
        {"id": "filled", "severity": "warn", "test": "not_all_empty", "column": "v"},
        {"id": "nn", "severity": "error", "test": "not_null", "column": "v"},
        {"id": "ok", "severity": "error", "test": "accepted_values", "column": "v", "values": ["a", "it's"]},
    ]
    got = {
        r["test"]: r
        for r in run_rules(con, "fct_x", mart_rules({"name": "fct_x", "checks": checks}, "int_x")).results
    }
    # Rows sharing a key, not keys: two rows repeat k = 1.
    assert (got["key"]["status"], got["key"]["observed"], got["key"]["rows_affected"]) == ("warn", 2.0, 2)
    assert (
        got["filled"]["status"] == "pass" and got["ok"]["status"] == "pass"
    )  # a null is not judged, as in dbt
    assert (got["nn"]["status"], got["nn"]["rows_affected"]) == ("fail", 1)


def test_a_compiled_mart_without_its_checks_is_refused(
    reg: Registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    dataset_id = LIVE[0]
    _patched(monkeypatch, dataset_id, checks=[])
    with pytest.raises(LiveModelsUnavailable, match="doesn't carry its data checks"):
        models_for(reg.get(dataset_id))
    # A file whose checks lack the row-count one (stale or hand-edited) is refused as strictly as the generator.
    others = [c for c in _mart(dataset_id)["checks"] if c["test"] != "rows_match"]
    _patched(monkeypatch, dataset_id, checks=others)
    with pytest.raises(LiveModelsUnavailable, match="row count against the publisher's rows"):
        models_for(reg.get(dataset_id))


def test_a_mart_check_reads_in_plain_words_and_names_its_column() -> None:
    """Each caveat's parenthesis agrees with its sentence, and a column check is recorded with its column, as a
    contract rule is: an all-empty column reads as 'Rows with a value in v (it should be more than 0; this copy
    measured 0)', with no row count claimed for it."""
    from health_data_registry.live import mart_rules
    from health_data_registry.quality import run_rules

    con = duckdb.connect(":memory:")
    con.execute("CREATE TABLE fct_x AS SELECT * FROM (VALUES (1, NULL), (2, NULL)) AS t(k, v)")
    con.execute("CREATE TABLE int_x AS SELECT 1")
    con.execute("CREATE TABLE fct_none AS SELECT * FROM fct_x WHERE false")
    checks = [{"id": "filled", "severity": "warn", "test": "not_all_empty", "column": "v"}]
    rules = mart_rules({"name": "fct_x", "checks": checks}, "int_x")
    report = run_rules(con, "fct_x", rules)
    (r,) = report.results
    assert (r["status"], r["column"], r["observed"], r["rows_affected"]) == ("warn", "v", 0.0, None)
    assert report.caveats() == [
        "A data check on this source gave a warning: Rows with a value in v (it should be more than 0; this copy "
        "measured 0). The numbers are shown as the publisher released them; compare with the publisher's page "
        "before relying on them."
    ]
    assert (
        run_rules(con, "fct_none", rules).results[0]["status"] == "pass"
    )  # an empty table passes, as in dbt


@pytest.mark.parametrize(
    ("check", "message"),
    [
        ({"id": "nn", "severity": "error", "test": "not_null"}, "names no column"),
        ({"id": "av", "severity": "error", "test": "accepted_values", "values": ["a"]}, "names no column"),
        ({"id": "ne", "severity": "warn", "test": "not_all_empty", "column": ""}, "names no column"),
    ],
)
def test_a_column_check_with_no_column_is_refused_in_plain_words(check: dict[str, Any], message: str) -> None:
    """A malformed check refuses the read through this module's own refusal, never a bare KeyError."""
    from health_data_registry.live import mart_rules

    with pytest.raises(LiveModelsUnavailable, match=message):
        mart_rules({"name": "fct_x", "checks": [check]}, "int_x")


def test_every_mart_check_passes_query_sqls_guard(monkeypatch: pytest.MonkeyPatch) -> None:
    """Mart checks come from a packaged file, not a reviewed contract, so each goes through the guard contract
    rules pass (allowlisted functions, its own relations only): a template that reached a file or network
    function would refuse the read, in CI, not only in review."""
    from health_data_registry import live

    for d in live.compiled_models().values():
        stg, inter, mart = d["models"]
        assert live.mart_rules(mart, inter["name"])  # every generated check passes
    monkeypatch.setattr(
        live,
        "_q",
        lambda name: "read_csv('/etc/passwd')" if name == "v" else '"' + name.replace('"', '""') + '"',
    )
    bad = [{"id": "nn", "severity": "error", "test": "not_null", "column": "v"}]
    with pytest.raises(LiveModelsUnavailable, match="not a query the guard accepts"):
        live.mart_rules({"name": "fct_x", "checks": bad}, "int_x")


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
    assert rows == (len(records) * _rows_per_record(reg.get(dataset_id)),)
    assert writes == []
    assert _files(work, lake, cache) == before
    assert all(p[0] in (None, "") for p in paths), paths
    assert spill is not None and str(spill[0]).replace(" ", "").upper() in ("0B", "0BYTES", "0.0B", "0")


def test_the_audit_catches_a_write(tmp_path: Path) -> None:
    """The watch itself works: a write during it is recorded."""
    with _no_writes() as writes:
        (tmp_path / "x.txt").write_text("x", encoding="utf-8")
    assert writes and "x.txt" in writes[0]


def test_a_mart_column_a_source_declares_may_be_empty_gets_no_filled_warning(reg: Registry) -> None:
    """A flag the source contract declares mayBeEmpty (empty wherever its count is published), and the meaning
    intermediate derives from it, are expected empty on a clean read: the mart's schema gives them no not-all-empty
    warning, as the source's own fill-rate check gives none, so a clean live read carries no false caveat."""
    contracts = _contracts()
    for dataset_id in LIVE:
        ds = reg.get(dataset_id)
        _path, contract = tg.live_mart(reg, ds, contracts)
        inherited = tg.mart_may_be_empty(contract, reg)
        warned = {c["column"] for c in _mart(dataset_id)["checks"] if c["test"] == "not_all_empty"}
        assert not inherited & warned
        for c in ds.contract.columns:
            # Exactly what quality.fill_rate_rules skips: mayBeEmpty and flag columns (flagFor).
            if (c.may_be_empty or c.flag_for is not None) and c.name in {
                str(p["name"]) for p in tg._mart_properties(contract)
            }:
                assert c.name in inherited
    detroit = reg.get("detroit_dhd_epi_annual")
    assert {"cases_flag", "cases_flag_meaning"} <= tg.mart_may_be_empty(
        tg.live_mart(reg, detroit, contracts)[1], reg
    )


def test_a_derived_or_re_sourced_mart_column_keeps_its_warning_under_a_may_be_empty_name(
    reg: Registry,
) -> None:
    """Only a pass-through under the same name inherits the source's mayBeEmpty: a column the mart derives
    (derivedBy), or fills from another input column (sourceField), keeps its not-all-empty warning even when it
    shares a declared flag's name, so an all-empty derivation is still caught."""
    import copy

    detroit = reg.get("detroit_dhd_epi_annual")
    _path, contract = tg.live_mart(reg, detroit)
    assert "cases_flag" in tg.mart_may_be_empty(contract, reg)

    def with_custom(extra: list[dict[str, Any]]) -> frozenset[str]:
        raw = copy.deepcopy(dict(contract.raw))
        (prop,) = [p for p in raw["schema"][0]["properties"] if p["name"] == "cases_flag"]
        prop["customProperties"] = [
            *[
                c
                for c in prop.get("customProperties") or []
                if c["property"] not in ("sourceField", "derivedBy")
            ],
            *extra,
        ]
        return tg.mart_may_be_empty(replace(contract, raw=raw), reg)

    assert "cases_flag" not in with_custom([{"property": "derivedBy", "value": {"value": "'x'"}}])
    assert "cases_flag" not in with_custom([{"property": "sourceField", "value": "deaths_flag"}])
    assert "cases_flag" in with_custom([{"property": "sourceField", "value": "cases_flag"}])


def test_one_level_per_place_counts_places_read_at_more_than_one_level() -> None:
    """As dbt's one_level_per_place (transform/macros/generic_tests.sql): a named place at two levels fails, an empty
    level is a level of its own, and a row with no place is not judged."""
    from health_data_registry.live import mart_rules
    from health_data_registry.quality import run_rules

    con = duckdb.connect(":memory:")
    con.execute(
        "CREATE TABLE fct_x AS SELECT * FROM (VALUES ('A', 'state'), ('A', 'state'), ('B', 'state'), ('B', NULL), "
        "('C', 'city'), ('C', 'state'), (NULL, 'state'), (NULL, 'city')) AS t(place, place_level)"
    )
    con.execute("CREATE TABLE int_x AS SELECT 1")
    check = {
        "id": "lvl",
        "severity": "warn",
        "test": "one_level_per_place",
        "place": "place",
        "level": "place_level",
    }
    (got,) = run_rules(con, "fct_x", mart_rules({"name": "fct_x", "checks": [check]}, "int_x")).results
    assert (got["status"], got["observed"]) == ("warn", 2.0)  # B (state and empty) and C (city and state)
    with pytest.raises(LiveModelsUnavailable, match="names no place or level"):
        mart_rules({"name": "fct_x", "checks": [{**check, "level": ""}]}, "int_x")


def test_a_one_level_per_place_test_without_its_columns_stops_make_contracts() -> None:
    test = {
        "one_level_per_place": {
            "name": "fct_x_lvl",
            "arguments": {"place": "p"},
            "config": {"severity": "warn"},
        }
    }
    rows = {"dbt_expectations.expect_table_row_count_to_equal_other_table": {
        "name": "fct_x_rows", "arguments": {"compare_model": "ref('int_x')"}}}  # fmt: skip
    yml = yaml.safe_dump({"models": [{"name": "fct_x", "data_tests": [rows, test], "columns": []}]})
    with pytest.raises(ValueError, match="names no place or level column"):
        tg.mart_checks(yml)


def test_a_flag_column_gets_no_filled_warning_as_the_fill_rate_check_gives_none(reg: Registry) -> None:
    """A flag column (flagFor) is empty wherever its count is published, so the source's fill-rate check skips it
    and the mart's schema gives it no not-all-empty warning either; a clean live read carries no false caveat."""
    contracts = _contracts()
    for dataset_id in LIVE:
        ds = reg.get(dataset_id)
        mart = tg.live_mart(reg, ds, contracts)[1]
        inherited = tg.mart_may_be_empty(mart, reg)
        flags = {c.name for c in ds.contract.columns if c.flag_for is not None}
        warned = {c["column"] for c in _mart(dataset_id)["checks"] if c["test"] == "not_all_empty"}
        assert not flags & warned, dataset_id
        assert flags & {str(p["name"]) for p in tg._mart_properties(mart)} <= inherited
