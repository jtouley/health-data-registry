"""The server answers from gate-passed marts (ADR 0020, decision 1; marts.py and query.Engine)."""

from __future__ import annotations

import json
from pathlib import Path

import duckdb
import pytest

from health_data_registry import build_manifest as bm
from health_data_registry import marts
from health_data_registry.query import Engine, QueryRefused
from health_data_registry.registry import Registry, load_registry
from health_data_registry.store import latest_snapshot

from .conftest import CATALOG, pass_toy_build, write_registry

TOY_MART = """\
apiVersion: v3.2.0
kind: DataContract
id: fct_toy_cases
name: Fact - toy
version: 0.1.0
status: draft
schema:
  - name: fct_toy_cases
    physicalName: fct_toy_cases
    physicalType: table
    logicalType: object
    description: "One row per toy row."
    customProperties:
      - {property: layer, value: marts}
      - {property: source, value: toy_cases}
      - {property: totalRows, value: none}
      - property: conformedDimensions
        value: {place: {column: place, keyedBy: name}, condition: {column: condition, keyedBy: label}, time: {column: year}}
    properties:
      - {name: place, physicalType: VARCHAR, logicalType: string, required: true, description: "Place.",
         customProperties: [{property: role, value: dimension}, {property: sourceField, value: reporting_area}]}
      - {name: year, physicalType: BIGINT, logicalType: integer, required: true, description: "Year.",
         customProperties: [{property: role, value: dimension}]}
      - {name: condition, physicalType: VARCHAR, logicalType: string, required: true, description: "Condition.",
         customProperties: [{property: role, value: dimension}]}
      - {name: cases, physicalType: BIGINT, logicalType: integer, required: false, description: "Cases.",
         customProperties: [{property: role, value: measure}]}
      - {name: rate_per_100k, physicalType: DOUBLE, logicalType: number, required: false, description: "Rate.",
         customProperties: [{property: role, value: measure}]}
      - name: value_status
        physicalType: VARCHAR
        logicalType: string
        required: true
        description: "Whether the count was published."
        customProperties:
          - {property: role, value: attribute}
          - {property: derivedBy, value: {cases: [{when: {column: cases, filled: true}, then: published}], otherwise: empty}}
customProperties:
  - {property: unreliableRule, value: {kind: none, description: "None of its own (toy)."}}
"""


def _with_mart(root: Path) -> Registry:
    (root / "contracts" / "models").mkdir(parents=True, exist_ok=True)
    (root / "contracts" / "models" / "fct_toy_cases.odcs.yaml").write_text(TOY_MART, encoding="utf-8")
    return load_registry(root)


@pytest.fixture
def mart_registry(registry: Registry) -> Registry:
    return _with_mart(registry.root)


def _build_db(lake: Path, at: Path, *, change: str = "") -> Path:
    """A dbt build's DuckDB file holding marts.fct_toy_cases, as the generated mart builds it from the snapshot."""
    found = latest_snapshot(lake, "toy_cases")
    assert found is not None
    con = duckdb.connect(str(at))
    con.execute(f"ATTACH '{found[0] / 'data.duckdb'}' AS snap (READ_ONLY)")
    con.execute("CREATE SCHEMA marts")
    con.execute(
        "CREATE TABLE marts.fct_toy_cases AS SELECT reporting_area AS place, year, condition, cases, rate_per_100k, "
        "CASE WHEN cases IS NOT NULL THEN 'published' ELSE 'empty' END AS value_status FROM snap.toy_cases"
    )
    if change:
        con.execute(change)
    con.close()
    return at


def _passed_with_marts(registry: Registry, lake: Path, tmp_path: Path, **kw: str) -> Path:
    build_id = pass_toy_build(registry, lake)
    folder = bm.build_dir(lake, build_id)
    marts.export(registry, _build_db(lake, tmp_path / "build.duckdb", **kw), folder, sha256=bm.sha256_file)
    return folder


def test_each_source_has_one_primary_mart_and_the_lineage_keeps_source_names(mart_registry: Registry) -> None:
    mart = marts.primary_mart(mart_registry, "toy_cases")
    assert mart is not None and mart.primary and mart.name == "fct_toy_cases"
    assert marts.lineage(mart.contract) == [
        ("place", "reporting_area"),
        ("year", "year"),
        ("condition", "condition"),
        ("cases", "cases"),
        ("rate_per_100k", "rate_per_100k"),
        ("value_status", "value_status"),
        ("place", "place"),  # the mart's own name beside its source name
    ]
    assert marts.missing_columns(mart_registry.get("toy_cases"), mart.contract) == []


def test_a_restricted_or_live_only_sources_mart_is_never_written(tmp_path: Path, lake: Path) -> None:
    """Hard rule 10: only a public-tier source's mart is ever a file, in builds/ or a hub release."""
    public = _with_mart(write_registry(tmp_path / "public"))
    assert marts.may_write(public.get("toy_cases"))
    live = _with_mart(
        write_registry(
            tmp_path / "live",
            catalog=CATALOG.replace("redistribution: true", "redistribution: false").replace(
                "hosting: public", "hosting: private"
            ),
        )
    )
    assert not marts.may_write(live.get("toy_cases"))
    folder = tmp_path / "build"
    listing = marts.export(live, _build_db(lake, tmp_path / "b.duckdb"), folder, sha256=bm.sha256_file)
    assert listing == {}
    assert not (folder / marts.MARTS_DIR).exists()


def test_export_writes_each_mart_once_with_its_sha256(
    mart_registry: Registry, lake: Path, tmp_path: Path
) -> None:
    folder = _passed_with_marts(mart_registry, lake, tmp_path)
    listing = json.loads((folder / marts.MARTS_FILE).read_text())
    entry = listing["fct_toy_cases"]
    assert entry["source"] == "toy_cases" and entry["primary"] and entry["rows"] > 0
    assert entry["sha256"] == bm.sha256_file(folder / entry["file"])
    # Written once: a rerun checks the files instead of rewriting them, and a changed file holds.
    assert marts.export(mart_registry, tmp_path / "unused.duckdb", folder, sha256=bm.sha256_file) == listing
    (folder / entry["file"]).write_bytes(b"not the mart")
    with pytest.raises(marts.MartError, match="not the one its build wrote"):
        marts.export(mart_registry, tmp_path / "unused.duckdb", folder, sha256=bm.sha256_file)


def test_the_engine_reads_a_gate_passed_mart_under_the_sources_names(
    mart_registry: Registry, lake: Path, tmp_path: Path
) -> None:
    folder = _passed_with_marts(mart_registry, lake, tmp_path)
    eng = Engine(mart_registry, lake)
    snap_rows = (
        duckdb.connect()
        .execute(f"SELECT count(*) FROM read_parquet('{folder / 'marts' / 'fct_toy_cases.parquet'}')")
        .fetchone()
    )
    rows = eng.connect().execute("SELECT count(*), count(value_status) FROM toy_cases").fetchone()
    assert rows == (snap_rows[0] if snap_rows else None, snap_rows[0] if snap_rows else None)
    assert eng.layers["toy_cases"]["layer"] == "mart" and eng.layers["toy_cases"]["model"] == "fct_toy_cases"
    m = eng.manifest("toy_cases")
    assert m.build_id == folder.name and not any("stored copy" in n for n in m.notes)
    assert eng.provenance("toy_cases")["read_from"]["build_id"] == folder.name
    # The metrics read it as before: the semantic model's columns are the source's own.
    out = eng.query_metric("toy_cases", "case_count", group_by=["year", "condition"])
    assert out["rows"]


def test_a_mart_file_that_isnt_the_one_its_build_wrote_is_refused_never_replaced(
    mart_registry: Registry, lake: Path, tmp_path: Path
) -> None:
    folder = _passed_with_marts(mart_registry, lake, tmp_path)
    (folder / "marts" / "fct_toy_cases.parquet").write_bytes(b"changed")
    eng = Engine(mart_registry, lake)
    eng.connect()
    with pytest.raises(
        QueryRefused, match="checked tables of .* were not used: its table file is not the one"
    ):
        eng.manifest("toy_cases")


def test_a_build_that_did_not_pass_is_never_read(mart_registry: Registry, lake: Path, tmp_path: Path) -> None:
    folder = _passed_with_marts(mart_registry, lake, tmp_path)
    doc = json.loads((folder / bm.MANIFEST_FILE).read_text())
    doc["verdict"]["status"] = "hold"
    (folder / bm.MANIFEST_FILE).chmod(0o644)
    (folder / bm.MANIFEST_FILE).write_text(json.dumps(doc))
    eng = Engine(mart_registry, lake)
    eng.connect()
    with pytest.raises(QueryRefused, match="could not be confirmed as one that passed"):
        eng.manifest("toy_cases")


def test_without_a_passed_build_the_snapshot_is_read_and_the_answer_says_so(
    mart_registry: Registry, lake: Path
) -> None:
    eng = Engine(mart_registry, lake)
    m = eng.manifest("toy_cases")
    assert eng.layers["toy_cases"]["layer"] == "snapshot"
    assert any("read from its stored copy, not from its checked tables" in n for n in m.notes)
    # A source with no mart at all is read as before, with no note.
    plain = Engine(_plain(mart_registry), lake)
    assert not any("stored copy" in n for n in plain.manifest("toy_cases").notes)


def _plain(registry: Registry) -> Registry:
    (registry.root / "contracts" / "models" / "fct_toy_cases.odcs.yaml").unlink()
    return load_registry(registry.root)


def test_parity_problems_name_a_changed_flag_and_a_dropped_row(
    mart_registry: Registry, lake: Path, tmp_path: Path
) -> None:
    mart = marts.primary_mart(mart_registry, "toy_cases")
    assert mart is not None
    found = latest_snapshot(lake, "toy_cases")
    assert found is not None
    db = _build_db(lake, tmp_path / "b.duckdb")
    con = duckdb.connect()
    con.execute(f"ATTACH '{db}' AS build (READ_ONLY)")
    con.execute(f"ATTACH '{found[0] / 'data.duckdb'}' AS snap (READ_ONLY)")
    ds = mart_registry.get("toy_cases")
    assert marts.parity_problems(con, ds, mart.contract, "build.marts.fct_toy_cases", "snap.toy_cases") == []
    con.execute("CREATE TABLE fewer AS SELECT * FROM snap.toy_cases LIMIT 1")
    problems = marts.parity_problems(con, ds, mart.contract, "build.marts.fct_toy_cases", "fewer")
    assert any("rows, the snapshot 1" in p for p in problems)
    assert any("only in the mart" in p for p in problems)


def test_a_passing_gate_writes_the_marts_and_a_missing_database_writes_none(
    mart_registry: Registry, lake: Path, tmp_path: Path
) -> None:
    from health_data_registry import release_gate as rg

    from .conftest import pin_toy_build
    from .test_release_gate import GOOD, TOY, target

    pinned = pin_toy_build(mart_registry, lake)
    ops = tmp_path / "ops"
    ops.mkdir()
    db = _build_db(lake, tmp_path / "build.duckdb")
    passed, message = rg.run(
        target(tmp_path, GOOD, pinned=pinned),
        ops,
        expected=TOY,
        inputs=pinned,
        lake=lake,
        marts_from=(mart_registry, db),
    )
    assert passed, message
    folder = bm.build_dir(lake, build_id_of_pin(pinned))
    assert marts.read_listing(folder)["fct_toy_cases"]["source"] == "toy_cases"
    eng = Engine(mart_registry, lake)
    eng.connect()
    assert eng.layers["toy_cases"]["layer"] == "mart"
    # A job that has only dbt's run record: the build still passes, with no marts (read as before, labelled).
    other = tmp_path / "other-lake"
    other.mkdir()
    for path in lake.rglob("*"):
        if path.is_file() and "builds" not in path.parts:
            dest = other / path.relative_to(lake)
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(path.read_bytes())
    ops2 = tmp_path / "ops2"
    ops2.mkdir()
    passed, message = rg.run(
        target(tmp_path, GOOD, invocation="inv-2", pinned=pinned),
        ops2,
        expected=TOY,
        inputs=pinned,
        lake=other,
        marts_from=(mart_registry, tmp_path / "no-such.duckdb"),
    )
    assert passed, message
    assert marts.read_listing(bm.build_dir(other, build_id_of_pin(pinned))) == {}


def build_id_of_pin(pinned: dict[str, object]) -> str:
    return bm.build_id_of(pinned)


def test_a_hub_release_carries_a_hosted_sources_marts_and_the_server_reads_them(tmp_path: Path) -> None:
    from health_data_registry.hub import Hub
    from health_data_registry.publish import export_public

    from .test_publish import RUN, make_lake, write_hub_registry

    reg = _with_mart(write_hub_registry(tmp_path / "reg"))
    lake = make_lake(tmp_path / "maint-lake", reg, tmp_path)
    folder = _passed_with_marts(reg, lake, tmp_path)
    out = tmp_path / "hub-release"
    export_public(reg, lake, str(out), run_date=RUN, build=folder.name)
    rel = json.loads((out / "manifest.json").read_text())
    listed = rel["files"]["toy_cases/marts/fct_toy_cases.parquet"]
    assert listed["sha256"] == json.loads((folder / marts.MARTS_FILE).read_text())["fct_toy_cases"]["sha256"]
    eng = Engine(
        registry=reg,
        lake=tmp_path / "no-lake",
        hub=Hub(url=str(out), cache=tmp_path / "c"),
        cache=tmp_path / "c",
    )
    m = eng.manifest("toy_cases")
    assert m.origin == "hub" and eng.layers["toy_cases"] == {
        "layer": "mart",
        "model": "fct_toy_cases",
        "version": "0.1.0",
        "build_id": folder.name,
    }
    assert eng.connect().execute(
        "SELECT count(*) FROM toy_cases WHERE value_status IS NOT NULL"
    ).fetchone() == (listed["rows"],)
    # Only the mart was downloaded, never the snapshot beside it.
    assert sorted(x.name for x in (tmp_path / "c").rglob("*.parquet")) == ["fct_toy_cases.parquet"]


def _staged(registry: Registry, lake: Path, tmp_path: Path) -> Path:
    staged = tmp_path / "staged"
    marts.export(registry, _build_db(lake, tmp_path / "staged.duckdb"), staged, sha256=bm.sha256_file)
    return staged


def test_marts_another_job_exported_are_checked_then_kept_with_a_passed_build(
    mart_registry: Registry, lake: Path, tmp_path: Path
) -> None:
    staged = _staged(mart_registry, lake, tmp_path)
    build = tmp_path / "build"
    adopted = marts.adopt(mart_registry, staged, build, sha256=bm.sha256_file)
    assert adopted["fct_toy_cases"]["sha256"] == bm.sha256_file(build / "marts" / "fct_toy_cases.parquet")
    assert marts.read_listing(build) == adopted


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ("bytes", "is not the one its listing names"),
        ("unknown", "is not a mart of the source it names"),
        ("outside", "names a file outside marts/"),
        ("source", "is not a mart of the source it names"),
    ],
)
def test_staged_marts_are_never_taken_on_trust(
    mart_registry: Registry, lake: Path, tmp_path: Path, change: str, message: str
) -> None:
    staged = _staged(mart_registry, lake, tmp_path)
    listing = json.loads((staged / marts.MARTS_FILE).read_text())
    if change == "bytes":
        (staged / "marts" / "fct_toy_cases.parquet").write_bytes(b"forged")
    elif change == "unknown":
        listing["fct_other"] = listing.pop("fct_toy_cases")
    elif change == "outside":
        listing["fct_toy_cases"]["file"] = "../../etc/passwd"
    else:
        listing["fct_toy_cases"]["source"] = "another_source"
    (staged / marts.MARTS_FILE).write_text(json.dumps(listing))
    build = tmp_path / "build"
    with pytest.raises(marts.MartError, match=message):
        marts.adopt(mart_registry, staged, build, sha256=bm.sha256_file)
    assert marts.read_listing(build) == {}


def test_a_live_only_sources_staged_mart_is_never_adopted(lake: Path, tmp_path: Path) -> None:
    public = _with_mart(write_registry(tmp_path / "public"))
    staged = _staged(public, lake, tmp_path)
    live = _with_mart(
        write_registry(
            tmp_path / "live",
            catalog=CATALOG.replace("redistribution: true", "redistribution: false").replace(
                "hosting: public", "hosting: private"
            ),
        )
    )
    with pytest.raises(marts.MartError, match="licence keeps it from being written"):
        marts.adopt(live, staged, tmp_path / "build", sha256=bm.sha256_file)


def test_the_gate_keeps_staged_marts_only_on_a_pass(
    mart_registry: Registry, lake: Path, tmp_path: Path
) -> None:
    from health_data_registry import release_gate as rg

    from .conftest import pin_toy_build
    from .test_release_gate import GOOD, TOY, target

    staged = _staged(mart_registry, lake, tmp_path)
    pinned = pin_toy_build(mart_registry, lake)
    ops = tmp_path / "ops"
    ops.mkdir()
    failing = [("model.p.stg_a", "error", None), *GOOD[1:]]
    passed, _ = rg.run(
        target(tmp_path, failing, invocation="held", pinned=pinned),
        ops,
        expected=TOY,
        inputs=pinned,
        lake=lake,
        marts_from=(mart_registry, staged),
    )
    assert not passed and not (bm.build_dir(lake, bm.build_id_of(pinned)) / marts.MARTS_FILE).exists()
    passed, message = rg.run(
        target(tmp_path, GOOD, pinned=pinned),
        ops,
        expected=TOY,
        inputs=pinned,
        lake=lake,
        marts_from=(mart_registry, staged),
    )
    assert passed, message
    assert "fct_toy_cases" in marts.read_listing(bm.build_dir(lake, bm.build_id_of(pinned)))


def test_export_marts_writes_a_folder_for_the_gate(
    mart_registry: Registry,
    lake: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from health_data_registry import cli

    monkeypatch.setattr(cli, "load_registry", lambda: mart_registry)
    db = _build_db(lake, tmp_path / "b.duckdb")
    out = tmp_path / "out"
    assert cli.main(["export-marts", "--database", str(db), "--out", str(out)]) == 0
    assert "Wrote 1 mart(s)" in capsys.readouterr().out
    assert marts.read_listing(out)["fct_toy_cases"]["source"] == "toy_cases"
    # A folder that already holds files is refused: an export never mixes with an earlier one.
    assert cli.main(["export-marts", "--database", str(db), "--out", str(out)]) == 1
    assert "is not empty" in capsys.readouterr().err
    # A database without the marts writes none, in plain words.
    empty = tmp_path / "empty.duckdb"
    duckdb.connect(str(empty)).close()
    assert cli.main(["export-marts", "--database", str(empty), "--out", str(tmp_path / "out2")]) == 1
    assert capsys.readouterr().err.startswith("No marts were written")
