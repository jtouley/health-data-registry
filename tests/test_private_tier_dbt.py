"""The private tier in dbt: the four abstract indexes (`private_store: rows`) get staging, intermediate and mart
models that read each source's own private store, through the build pin, only when a build turns the private tier
on, and nothing of them reaches the public build, the release gate's expectations or export-public (hard rules 4
and 10)."""

from __future__ import annotations

import hashlib
import json
import shutil
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import duckdb
import jinja2
import pytest
import yaml
from dbt.adapters.duckdb.utils import SourceConfig

from health_data_registry import build_manifest as bm
from health_data_registry import dbt_raw, private
from health_data_registry import release_gate as rg
from health_data_registry import transform_gen as tg
from health_data_registry.dbt_raw import PROVENANCE, empty_sql
from health_data_registry.registry import load_registry

REPO = Path(__file__).resolve().parents[1]
FIXTURES = REPO / "tests" / "fixtures" / "transform"
FIELDS = ["doi", "year", "abstract_tier"]
ABSTRACTS = {  # keyed by DOI
    "apic_abstracts", "bashh_abstracts", "hivglasgow_abstracts", "icid_abstracts", "idweek_abstracts",
    "ipasc_abstracts", "shea_abstracts", "stihiv_abstracts", "stjude_abstracts",
}  # fmt: skip
CROI = {"croi_abstracts_index", "croi_abstracts_text"}  # keyed by the page's address (#300)
PAPERS = {"pubmed_case_reports"}  # keyed by PMID (ADR 0031)
OPENALEX = {"openalex_works", "openalex_lookups"}  # keyed by OpenAlex id and by the id asked (ADR 0032)
PRIVATE_TIER = ABSTRACTS | CROI | PAPERS | OPENALEX
REGISTRY = load_registry(REPO)
ENTRY = REGISTRY.get("idweek_abstracts").entry


def _lake(tmp_path: Path) -> Path:
    """A copy of the fixture lake's idweek_abstracts private store (two complete partitions)."""
    lake = tmp_path / "lake"
    shutil.copytree(FIXTURES / "private" / "idweek_abstracts", lake / "private" / "idweek_abstracts")
    return lake


def _folder(lake: Path) -> Path:
    return lake / "private" / "idweek_abstracts"


def _rows(sql: str) -> list[tuple[Any, ...]]:
    return duckdb.connect().execute(sql + " ORDER BY ALL").fetchall()


def _shas(lake: Path) -> dict[str, str]:
    return {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(_folder(lake).glob("*.jsonl"))}


def _source(identifier: str = "idweek_abstracts") -> SourceConfig:
    return SourceConfig(
        name="private_raw",
        identifier=identifier,
        schema="private_raw",
        database=None,
        meta={"source_fields": FIELDS, "private_store": "rows", "live_only": False},
        tags=[],
    )


# ------------------------------------------------------------------------------------------------ generation


def test_the_private_tier_sources_are_the_abstract_indexes_and_croi_and_are_modelled() -> None:
    assert {ds.id for ds in tg.private_tier(REGISTRY)} == PRIVATE_TIER
    assert {ds.id for ds in tg.modelled(REGISTRY)} >= PRIVATE_TIER
    assert not PRIVATE_TIER & {ds.id for ds in [*tg.stored(REGISTRY), *tg.live_only(REGISTRY)]}


def test_every_private_model_is_off_unless_the_private_tier_is_on_and_in_its_own_schema() -> None:
    files = tg.generate(REGISTRY)
    names = tg.private_model_names(REGISTRY)
    assert {f"{layer}_{i}" for i in PRIVATE_TIER for layer in ("stg", "int")} <= names
    assert {"fct_research_abstracts", "fct_research_abstract_tags"} <= names
    assert {"fct_croi_abstracts", "fct_croi_abstract_tags", "fct_croi_abstract_texts"} <= names
    sql = {p.stem: text for p, text in files.items() if p.suffix == ".sql"}
    for name in names:
        assert tg.PRIVATE_CONFIG in sql[name].splitlines(), name
        schema = next(text for p, text in files.items() if p.suffix == ".yml" and p.stem == name)
        assert f"- {tg.PRIVATE_TAG}\n" in schema, name
    # No other model reads a private one, so turning the tier off can't break a public model.
    for name, text in sql.items():
        if name not in names:
            assert not any(f"ref('{n}')" in text for n in names), name
            assert f"source('{tg.PRIVATE_SOURCE}'" not in text, name
    assert "{{ source('private_raw', 'idweek_abstracts') }}" in sql["stg_idweek_abstracts"]


def test_the_private_sources_are_a_raw_source_of_their_own() -> None:
    doc = json.loads(json.dumps(yaml.safe_load(tg.raw_sources(REGISTRY))))
    by_name = {s["name"]: s for s in doc["sources"]}
    assert {t["name"] for t in by_name[tg.PRIVATE_SOURCE]["tables"]} == PRIVATE_TIER
    assert not PRIVATE_TIER & {t["name"] for t in by_name["raw"]["tables"]}
    for t in by_name[tg.PRIVATE_SOURCE]["tables"]:
        assert t["meta"]["private_store"] == "rows" and t["meta"]["live_only"] is False


def test_the_abstract_fact_never_carries_the_text() -> None:
    files = tg.generate(REGISTRY)
    fact = files[tg.MODELS_DIR / "marts" / "fct_research_abstracts.sql"]
    assert '"abstract_text"' not in fact
    for i in sorted(ABSTRACTS):
        assert f"from {{{{ ref('int_{i}') }}}}" in fact
    tags = files[tg.MODELS_DIR / "marts" / "fct_research_abstract_tags.sql"]
    assert "abstract_text" not in tags and "{{ ref('fct_research_abstracts') }}" in tags


def _contract(text: str) -> Any:
    from health_data_registry.registry import load_yaml, parse_contract

    doc = load_yaml(text)
    return parse_contract(doc, expected_id=str(doc["id"]))


def _fact_text() -> str:
    return (REPO / tg.MODEL_CONTRACTS / "fct_research_abstracts.odcs.yaml").read_text(encoding="utf-8")


def test_a_model_that_stacks_private_rows_must_say_it_is_private() -> None:
    public = _contract(_fact_text().replace("      - {property: tier, value: private}\n", ""))
    with pytest.raises(ValueError, match="declares tier: private"):
        tg.stacked_sql(REGISTRY, public, "x")
    nothing = _contract(
        _fact_text().replace("domain: research_landscape, tableShape", "domain: none, tableShape")
    )
    with pytest.raises(ValueError, match="matches no modelled dataset"):
        tg.stacked_sql(REGISTRY, nothing, "x")
    odd = _contract(
        _fact_text().replace("{property: tier, value: private}", "{property: tier, value: public}")
    )
    with pytest.raises(ValueError, match="tier is private, or it declares none"):
        tg.is_private_model(odd)


def test_a_tag_model_reading_a_private_fact_must_say_it_is_private() -> None:
    tags_text = (REPO / tg.MODEL_CONTRACTS / "fct_research_abstract_tags.odcs.yaml").read_text(
        encoding="utf-8"
    )
    fact = _contract(_fact_text())
    public = _contract(tags_text.replace("      - {property: tier, value: private}\n", ""))
    with pytest.raises(ValueError, match="declares tier: private"):
        tg.unnested_sql(public, "x", {fact.id: fact})
    with pytest.raises(ValueError, match="has no model contract"):
        tg.unnested_sql(_contract(tags_text), "x", {})
    short = _contract(tags_text.replace("geography: geography_tags}", "}"))
    with pytest.raises(ValueError, match="exactly the unnested lists"):
        tg.unnested_sql(short, "x", {fact.id: fact})


# ------------------------------------------------------------------------------------------------ reading


def test_without_a_pin_the_store_is_read_with_its_version_and_each_rows_partition_sha256(
    tmp_path: Path,
) -> None:
    lake = _lake(tmp_path)
    shas = _shas(lake)
    sql, warning = dbt_raw.private_load_sql(lake, "idweek_abstracts", FIELDS, kind="rows", entry=ENTRY)
    assert warning is None
    rows = _rows(sql)
    version = "private-" + hashlib.sha256("".join(shas.values()).encode()).hexdigest()[:12]
    assert [r[:2] for r in rows] == [
        ("10.5555/synthetic.idweek_abstracts.2024.1", "2024"),
        ("10.5555/synthetic.idweek_abstracts.2024.2", "2024"),
        ("10.5555/synthetic.idweek_abstracts.2025.3", "2025"),
    ]
    assert {r[3] for r in rows} == {version}
    assert [r[4] for r in rows] == [shas["year=2024.jsonl"]] * 2 + [shas["year=2025.jsonl"]]
    # The partition file name is read only to name its sha256; it is never a column.
    assert [d[0] for d in duckdb.connect().execute(sql).description] == [*FIELDS, *PROVENANCE]


def test_a_sample_is_left_out_and_a_missing_store_is_empty(tmp_path: Path) -> None:
    sql, warning = dbt_raw.private_load_sql(
        tmp_path / "nowhere", "idweek_abstracts", FIELDS, kind="rows", entry=ENTRY
    )
    assert sql == empty_sql(FIELDS)
    assert warning is not None and "has no private store on this machine" in warning
    lake = _lake(tmp_path)
    manifest = _folder(lake) / "year=2025.manifest.json"
    manifest.write_text(json.dumps({**json.loads(manifest.read_text()), "complete": False}))
    sql, warning = dbt_raw.private_load_sql(lake, "idweek_abstracts", FIELDS, kind="rows", entry=ENTRY)
    assert {r[1] for r in _rows(sql)} == {"2024"}
    assert warning == (
        "idweek_abstracts: partitions year=2025 were not read in full (a sample, a year still being crawled, or no manifest), so "
        "stg_idweek_abstracts leaves them out. Run the full harvest, or let the crawl finish, to include them."
    )
    (_folder(lake) / "year=2024.manifest.json").unlink()
    sql, warning = dbt_raw.private_load_sql(lake, "idweek_abstracts", FIELDS, kind="rows", entry=ENTRY)
    assert sql == empty_sql(FIELDS)
    assert warning is not None and "partitions year=2024, year=2025 were not read in full" in warning


def test_a_partition_that_no_longer_matches_its_manifest_stops_the_build(tmp_path: Path) -> None:
    lake = _lake(tmp_path)
    part = _folder(lake) / "year=2024.jsonl"
    part.write_text(part.read_text().replace("Synthetic abstract 1", "Edited abstract 1"))
    with pytest.raises(private.PrivateStoreChanged, match=r"year=2024\.jsonl in its private store no longer"):
        dbt_raw.private_load_sql(lake, "idweek_abstracts", FIELDS, kind="rows", entry=ENTRY)
    with pytest.raises(bm.BuildManifestError, match="its private store can't be pinned"):
        bm.private_inputs(REGISTRY, lake)


def test_the_pin_names_private_stores_only_when_asked(tmp_path: Path) -> None:
    lake = _lake(tmp_path)
    assert not ABSTRACTS & set(bm.resolve_inputs(REGISTRY, lake))
    pinned = bm.resolve_inputs(REGISTRY, lake, private_tier=True)
    assert set(pinned) >= ABSTRACTS
    entry = pinned["idweek_abstracts"]
    # A raw source's keys with no load, so nothing that reads snapshots takes it for one.
    assert (entry["snapshot_id"], entry["records"], entry["raw_sha256"], entry["partial"]) == (
        None,
        None,
        [],
        False,
    )
    shas = _shas(lake)
    assert entry["private_store"]["partitions"] == [
        {
            "file": name,
            "sha256": sha,
            "rows": json.loads((_folder(lake) / name.replace(".jsonl", ".manifest.json")).read_text())[
                "rows"
            ],
        }  # fmt: skip
        for name, sha in shas.items()
    ]
    assert pinned["apic_abstracts"]["private_store"] == {"version": None, "partitions": [], "left_out": []}
    contracts = bm.contract_files(REGISTRY, private_tier=True)["sources"]
    assert set(contracts) >= ABSTRACTS and not ABSTRACTS & set(bm.contract_files(REGISTRY)["sources"])
    assert set(bm.semantic_files(REGISTRY, private_tier=True)) >= ABSTRACTS
    assert any("private store private-" in line for line in bm.summary({"inputs": pinned}))


def test_with_a_pin_dbt_reads_only_the_pinned_partitions_from_hashed_copies(tmp_path: Path) -> None:
    lake = _lake(tmp_path)
    inputs = bm.resolve_inputs(REGISTRY, lake, private_tier=True)
    copies = tmp_path / "copies"
    copies.mkdir()
    sql, warning = dbt_raw.private_pinned_sql(
        lake, "idweek_abstracts", FIELDS, inputs, copies=copies, entry=ENTRY
    )
    assert warning is None and len(_rows(sql)) == 3
    assert str(lake) not in sql  # read from the copies, never the store itself
    assert {r[3] for r in _rows(sql)} == {inputs["idweek_abstracts"]["private_store"]["version"]}
    # A partition changed after the pin is refused, whatever its manifest says.
    part = _folder(lake) / "year=2025.jsonl"
    part.write_text(part.read_text().replace("Synthetic", "Changed"))
    with pytest.raises(dbt_raw.PinnedLoadRefused, match="no longer holds the bytes the build pinned"):
        dbt_raw.private_pinned_sql(lake, "idweek_abstracts", FIELDS, inputs, copies=copies, entry=ENTRY)
    # A pin made without --private-tier names no private store, so the source fails rather than reading one.
    plain = bm.resolve_inputs(REGISTRY, lake)
    with pytest.raises(dbt_raw.PinnedLoadRefused, match="pin-build --private-tier"):
        dbt_raw.private_pinned_sql(lake, "idweek_abstracts", FIELDS, plain, copies=copies, entry=ENTRY)
    bad = {"idweek_abstracts": {"private_store": {"version": "v", "partitions": [{"file": "../x.jsonl"}]}}}
    with pytest.raises(dbt_raw.PinnedLoadRefused, match="is not a partition file"):
        dbt_raw.private_pinned_sql(lake, "idweek_abstracts", FIELDS, bad, copies=copies, entry=ENTRY)
    empty = {"idweek_abstracts": {"private_store": {"version": None, "partitions": []}}}
    sql, warning = dbt_raw.private_pinned_sql(
        lake, "idweek_abstracts", FIELDS, empty, copies=copies, entry=ENTRY
    )
    assert sql == empty_sql(FIELDS) and warning is not None and "no complete partition" in warning


def test_the_plugin_reads_private_raw_from_the_private_store(tmp_path: Path, capsys: Any) -> None:
    lake = _lake(tmp_path)
    plugin = dbt_raw.Plugin(name="hdr_raw", plugin_config={"lake": str(lake)})
    con = duckdb.connect()
    plugin.configure_connection(con)
    assert con.execute(
        "SELECT count(*) FROM duckdb_schemas() WHERE schema_name = 'private_raw'"
    ).fetchone() == (1,)
    assert len(plugin.load(_source()).fetchall()) == 3
    assert plugin.load(_source("shea_abstracts")).fetchall() == []
    assert "shea_abstracts has no private store on this machine" in capsys.readouterr().err


# ------------------------------------------------------------------------------------------------ never public


def test_private_tier_models_are_never_expected_of_the_public_build() -> None:
    expected = rg.expected_from(REGISTRY)
    assert not tg.private_model_names(REGISTRY) & expected.models
    for ds_id in ABSTRACTS:
        assert not any(t.startswith(f"{ds_id}_") for t in expected.tests)
    assert "fct_cdc_heptracker" in expected.models


def test_private_store_rows_in_the_lake_never_reach_a_public_release(tmp_path: Path) -> None:
    """A private-tier source's rows sit in the same lake as the public snapshots (lake/private/<id>/), where the
    private dbt models read them. Nothing of them reaches the public release: no file, no row, no DOI, no text,
    not even the source's name, and the release still passes its own pre-publish checks. One store holds a
    CROI-style row whose licence forbids sharing its text, the case hard rule 10 is for."""
    from health_data_registry.publish import check_release, export_public
    from tests.publish_helpers import RUN, make_lake, write_hub_registry

    reg = load_registry(write_hub_registry(tmp_path / "reg"))
    lake = make_lake(tmp_path / "lake", reg, tmp_path)
    shutil.copytree(FIXTURES / "private", lake / "private")
    marker = "PRIVATE-SENTINEL-7f3a"
    store = lake / "private" / "croi_abstracts"
    store.mkdir(parents=True)
    body = json.dumps({"doi": f"10.5555/{marker}", "abstract_text": f"CROI text {marker}"}) + "\n"
    (store / "year=2025.jsonl").write_text(body)
    sha = hashlib.sha256(body.encode()).hexdigest()
    (store / "year=2025.manifest.json").write_text(json.dumps({"complete": True, "rows": 1, "sha256": sha}))
    private_ids = {p.name for p in (lake / "private").iterdir()}
    private_dois = {
        # CROI's rows have a page and no DOI; PubMed's records, stored as sent, have their id; a lookup, what was
        # asked.
        next(row[k] for k in ("doi", "page_url", "pmid", "asked_id") if row.get(k))
        for f in (lake / "private").rglob("*.jsonl")
        for line in f.read_text().splitlines()
        if line.strip()
        for row in [json.loads(line)]
    }
    assert private_ids > PRIVATE_TIER and len(private_dois) > 4

    out = tmp_path / "hub"
    rel = export_public(reg, lake, str(out), run_date=RUN)
    assert check_release(reg, lake, out) == []
    assert not private_ids & {*rel.hosted, *rel.listed}
    staged = [p for p in out.rglob("*") if p.is_file()]
    assert staged and not any(part in private_ids or part == "private" for p in staged for part in p.parts)
    for path in staged:
        data = path.read_bytes()
        assert marker.encode() not in data, path
        assert not any(doi.encode() in data for doi in private_dois), path
        assert not any(i.encode() in data for i in private_ids), path


# ------------------------------------------------------------------------------------------------ fix round (#784)


def test_the_gate_holds_a_build_that_turns_the_private_tier_on_however_it_was_turned_on(
    tmp_path: Path,
) -> None:
    """The var may be pinned in transform/dbt_project.yml rather than passed with --vars, so the gate refuses it
    there too, and also refuses any run whose manifest declares a private-tagged node."""
    from tests.release_gate_helpers import GOOD, TOY, target

    assert (rg.PRIVATE_TAG, rg.PRIVATE_VAR) == (tg.PRIVATE_TAG, tg.PRIVATE_VAR)
    pinned = {"code": {"commit": "c1"}, "engines": {"dbt-core": "1.12.7"}}
    on = {**pinned, "vars": {"private_tier": True}}
    by_var = rg.read_build(target(tmp_path, GOOD, invocation="var", pinned=on), expected=TOY, inputs=on)
    assert not by_var.servable and "pins the dbt var private_tier on" in by_var.reason()
    t = target(tmp_path, GOOD, invocation="tag", pinned=pinned)
    doc = json.loads((t / "manifest.json").read_text())
    doc["nodes"]["model.p.fct_research_abstracts"] = {
        "name": "fct_research_abstracts",
        "resource_type": "model",
        "config": {"tags": ["marts", "private"]},
    }
    (t / "manifest.json").write_text(json.dumps(doc))
    by_tag = rg.read_build(t, expected=TOY, inputs=pinned)
    assert not by_tag.servable and "of the private tier (fct_research_abstracts)" in by_tag.reason()
    off = {**pinned, "vars": {"private_tier": False}}
    assert rg.read_build(
        target(tmp_path, GOOD, invocation="off", pinned=off), expected=TOY, inputs=off
    ).servable


def test_a_stacked_column_keeps_its_sources_type() -> None:
    cast = _contract(
        _fact_text().replace(
            "      - name: retrieved_at\n        physicalType: VARCHAR\n        logicalType: string",
            "      - name: retrieved_at\n        physicalType: TIMESTAMP\n        logicalType: timestamp",
        )
    )
    with pytest.raises(ValueError, match="a stacked column keeps its source's type"):
        tg.stacked_sql(REGISTRY, cast, "x")
    assert "try_cast" not in tg.stacked_sql(REGISTRY, _contract(_fact_text()), "x")


def test_an_unnests_key_the_contract_lacks_is_refused_in_plain_words() -> None:
    tags_text = (REPO / tg.MODEL_CONTRACTS / "fct_research_abstract_tags.odcs.yaml").read_text(
        encoding="utf-8"
    )
    fact = _contract(_fact_text())
    odd = _contract(tags_text.replace("key: tag_kind", "key: kind_of_tag"))
    with pytest.raises(ValueError, match="names kind_of_tag, which the contract has no column for"):
        tg.unnested_sql(odd, "x", {fact.id: fact})


def test_a_private_tier_source_reads_a_renamed_field_from_the_column_its_store_writes() -> None:
    """The store writes each row under its contract's column names (private.write_rows); a column that reads a
    printed field (CROI's "Abstract Number") is read from that column and handed to staging under the field's name,
    so staging reads what the read path reads (query.Engine._read_private)."""
    doc = yaml.safe_load(tg.raw_sources(REGISTRY))
    tables = {t["name"]: t for s in doc["sources"] for t in s["tables"]}
    croi = tables["croi_abstracts_index"]["meta"]["stored_as"]
    assert croi["Abstract Number"] == "abstract_number" and croi["document_url"] == "page_url"
    assert tables["idweek_abstracts"]["meta"]["stored_as"] == {}
    lake = FIXTURES
    fields = ["Abstract Number", "year", "document_url", "title"]
    sql, warning = dbt_raw.private_load_sql(
        lake,
        "croi_abstracts_index",
        fields,
        croi,
        kind="rows",
        entry=REGISTRY.get("croi_abstracts_index").entry,
    )
    assert warning is None
    got = _rows(f'SELECT "Abstract Number", year, document_url, title FROM ({sql})')
    assert got[0][:2] == ("101", "2025") and got[0][2].endswith("-101-2025/")
    # Without the map, a renamed field reads a name no stored row has: empty, never another column's value.
    bare, _ = dbt_raw.private_load_sql(
        lake, "croi_abstracts_index", fields, kind="rows", entry=REGISTRY.get("croi_abstracts_index").entry
    )
    assert {r[0] for r in _rows(f'SELECT "Abstract Number" FROM ({bare})')} == {None}
    ds = REGISTRY.get("croi_abstracts_index")
    renamed = [c for c in ds.contract.columns if c.source_field != c.name]
    assert renamed and all(tg.stored_as(ds)[c.source_field] in ds.contract.column_names for c in renamed)


def test_a_field_two_columns_read_is_read_from_one_column_by_dbt_and_the_server_and_both_agree(
    tmp_path: Path,
) -> None:
    """CROI's page_url and source_url both read document_url. dbt (stored_as) and the server
    (Engine._read_private) read the field from the same stored column (Contract.stored_columns: the first in
    contract order), and the fixture stores hold the same value in both columns on every row."""
    from health_data_registry.query import Engine

    ds = REGISTRY.get("croi_abstracts_index")
    readers = [c.name for c in ds.contract.columns if c.source_field == "document_url"]
    assert readers == ["page_url", "source_url"]
    assert ds.contract.stored_columns["document_url"] == tg.stored_as(ds)["document_url"] == "page_url"
    for src in tg.private_tier(REGISTRY):
        shared: dict[str, list[str]] = {}
        for c in src.contract.columns:
            shared.setdefault(c.source_field, []).append(c.name)
        twice = {f: cols for f, cols in shared.items() if len(cols) > 1}
        assert all(f not in tg.stored_as(src) or tg.stored_as(src)[f] == src.contract.stored_columns[f]
                   for f in shared)  # fmt: skip
        for path in sorted((FIXTURES / "private" / src.id).glob("*.jsonl")):
            for line in path.read_text(encoding="utf-8").splitlines():
                row = json.loads(line)
                for f, cols in twice.items():
                    assert len({row.get(c) for c in cols}) == 1, (src.id, path.name, f, cols)
    # The server hands staging the value from page_url, as dbt reads it, even where source_url differs.
    lake = tmp_path / "lake"
    shutil.copytree(FIXTURES / "private" / ds.id, lake / "private" / ds.id)
    engine = Engine(registry=REGISTRY, lake=lake, hub=None, fetch_at_run_time=False)
    data = lake / "private" / ds.id / "year=2026.jsonl"
    rows = [{**json.loads(x), "source_url": "https://www.croiconference.org/elsewhere/"}
            for x in data.read_text(encoding="utf-8").splitlines()]  # fmt: skip
    data.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    meta = lake / "private" / ds.id / "year=2026.manifest.json"
    doc = json.loads(meta.read_text(encoding="utf-8"))
    doc["sha256"] = hashlib.sha256(data.read_bytes()).hexdigest()
    meta.write_text(json.dumps(doc), encoding="utf-8")
    records, _ = engine._read_private(ds)
    assert {r["document_url"] for r in records if r["year"] == "2026"} == {
        "https://www.croiconference.org/abstract/synthetic-abstract-101-2026/"
    }


def test_a_text_mart_warns_on_a_key_its_index_mart_lacks() -> None:
    """The croi_abstract entity (semantic models) becomes a warn-severity test that every page_url
    in fct_croi_abstract_texts exists in fct_croi_abstracts; no other mart gets one."""
    files = tg.generate(REGISTRY)
    texts = yaml.safe_load(files[tg.MODELS_DIR / "marts" / "fct_croi_abstract_texts.yml"])
    (found,) = [t["keys_exist_in"] for t in texts["models"][0]["data_tests"] if "keys_exist_in" in t]
    assert found == {
        "name": "fct_croi_abstract_texts_croi_abstract_in_fct_croi_abstracts",
        "arguments": {"to": "ref('fct_croi_abstracts')", "columns": ["page_url"], "to_columns": ["page_url"]},
        "config": {"severity": "warn"},
    }  # fmt: skip
    others = [p for p, text in files.items() if p.suffix == ".yml" and "_croi_abstract_in_" in text]
    assert others == [tg.MODELS_DIR / "marts" / "fct_croi_abstract_texts.yml"]
    macro = (REPO / "transform" / "macros" / "generic_tests.sql").read_text(encoding="utf-8")
    assert "{% test keys_exist_in(model, to, columns, to_columns) %}" in macro


def _referred(ref: str) -> str:
    """The table a ref() names, as dbt would render it."""
    return ref.removeprefix("ref('").removesuffix("')")


def _rendered(sql: str) -> str:
    """SQL with the dbt project's own vars filled in."""
    project = yaml.safe_load((REPO / "transform" / "dbt_project.yml").read_text(encoding="utf-8"))
    env = jinja2.Environment(autoescape=jinja2.select_autoescape(default_for_string=False))
    return env.from_string(sql).render(var=project["vars"].__getitem__)


def _broken_rows(test: dict[str, Any], con: duckdb.DuckDBPyConnection, model: str) -> list[tuple[Any, ...]]:
    """A generated reconciliation test's rows on a synthetic table set: its macro, rendered and run in DuckDB."""
    ((name, spec),) = test.items()
    macros = (REPO / "transform" / "macros" / "generic_tests.sql").read_text(encoding="utf-8")
    macros = macros.replace("{% test ", "{% macro ").replace("{% endtest %}", "{% endmacro %}")
    # The output is SQL for DuckDB, never HTML, so a string template is not escaped.
    env = jinja2.Environment(autoescape=jinja2.select_autoescape(default_for_string=False))
    env.globals["adapter"] = SimpleNamespace(quote=lambda c: f'"{c}"')
    module = env.from_string(macros).module
    args = dict(spec["arguments"])
    if where := spec.get("config", {}).get("where"):  # dbt passes the model as a filtered, aliased subquery
        model = f"(select * from {model} where {_rendered(where)}) dbt_subquery"
    if "to" in args:
        args["to"] = _referred(args["to"])
    if "parts" in args:
        args["parts"] = [_referred(x) for x in args["parts"]]
    if "from_model" in args:
        args["from_model"] = _referred(args["from_model"])
    return con.execute(getattr(module, name)(model, **args)).fetchall()


def test_a_stacked_or_unnested_mart_that_loses_a_row_fails_its_test() -> None:
    # #803: only the one-row-per-key test watched these marts, so a dropped row left the build green.
    files = tg.generate(REGISTRY)

    def reconciliation(mart: str, kind: str) -> dict[str, Any]:
        doc = yaml.safe_load(files[tg.MODELS_DIR / "marts" / f"{mart}.yml"])
        (found,) = [t for t in doc["models"][0]["data_tests"] if kind in t]
        assert rg.structural(found[kind]["name"], kind) and "config" not in found[kind]
        return found

    con = duckdb.connect()
    stacked = reconciliation("fct_research_abstracts", "rows_match_sum")
    for i in sorted(ABSTRACTS):
        con.execute(f"CREATE TABLE int_{i} AS SELECT 1 AS n")
    con.execute(f"CREATE TABLE stack AS SELECT * FROM range({len(ABSTRACTS)})")
    assert _broken_rows(stacked, con, "stack") == []
    con.execute("DELETE FROM stack WHERE rowid = 0")
    assert _broken_rows(stacked, con, "stack") == [(len(ABSTRACTS) - 1, len(ABSTRACTS))]

    tags = reconciliation("fct_research_abstract_tags", "every_list_piece_has_a_row")
    args = tags["every_list_piece_has_a_row"]["arguments"]
    sep, key = args["separator"], args["key"]
    columns = ", ".join(f"'a{sep} {sep}b' AS {c}" for c in args["lists"].values())
    con.execute(f"CREATE TABLE fct_research_abstracts AS SELECT {columns}")
    rows = " UNION ALL ".join(f"SELECT '{code}' AS {key} FROM range(2)" for code in args["lists"])
    con.execute(f"CREATE TABLE tags AS {rows}")
    assert _broken_rows(tags, con, "tags") == []
    first = next(iter(args["lists"]))
    con.execute(f"DELETE FROM tags WHERE rowid = (SELECT min(rowid) FROM tags WHERE {key} = '{first}')")
    assert _broken_rows(tags, con, "tags") == [(first, 2, 1)]


def test_the_calendar_checks_find_a_wrong_week_end_and_a_week_the_calendar_lacks() -> None:
    # #467, #639: one is an error the release gate holds on and one a warning, so each is shown failing.
    con = duckdb.connect()
    calendar = REPO / "transform" / "models" / "reference" / "mmwr_calendar.sql"
    con.execute(f"CREATE TABLE mmwr_calendar AS {_rendered(calendar.read_text(encoding='utf-8'))}")
    (staged,) = tg.week_ending_tests(REGISTRY.get("cdc_fluview_ilinet"))
    year, week, date = staged["keys_exist_in"]["arguments"]["columns"]
    con.execute(
        f'CREATE TABLE stg AS SELECT mmwr_year AS "{year}", mmwr_week AS "{week}", week_end AS "{date}" '
        "FROM mmwr_calendar WHERE mmwr_year = 2024"
    )
    con.execute("INSERT INTO stg VALUES (1990, 1, DATE '1990-01-06'), (2024, 1, NULL)")  # neither is checked
    assert _broken_rows(staged, con, "stg") == []
    con.execute(f'UPDATE stg SET "{date}" = "{date}" + 1 WHERE "{year}" = 2024 AND "{week}" = 7')
    assert [r[:2] for r in _broken_rows(staged, con, "stg")] == [(2024, 7)]

    (mart,) = yaml.safe_load(tg.generate(REGISTRY)[tg.MODELS_DIR / "marts" / "fct_cdc_nndss_weekly.yml"])[
        "models"
    ]
    (joined,) = [
        t
        for t in mart["data_tests"]
        if "weeks_in_mmwr_calendar" in t.get("keys_exist_in", {}).get("name", "")
    ]
    columns = joined["keys_exist_in"]["arguments"]["columns"]
    to = joined["keys_exist_in"]["arguments"]["to_columns"]
    picked = ", ".join(f'{t} AS "{c}"' for t, c in zip(to, columns, strict=True))
    con.execute(f"CREATE TABLE mart AS SELECT {picked} FROM mmwr_calendar")
    assert _broken_rows(joined, con, "mart") == []
    con.execute("INSERT INTO mart VALUES (2024, 60)")
    assert _broken_rows(joined, con, "mart") == [(2024, 60)]


def test_the_croi_facts_are_keyed_by_page_and_never_carry_the_text() -> None:
    files = tg.generate(REGISTRY)
    fact = files[tg.MODELS_DIR / "marts" / "fct_croi_abstracts.sql"]
    texts = files[tg.MODELS_DIR / "marts" / "fct_croi_abstract_texts.sql"]
    research = files[tg.MODELS_DIR / "marts" / "fct_research_abstracts.sql"]
    assert "{{ ref('int_croi_abstracts_index') }}" in fact and "{{ ref('int_croi_abstracts_text') }}" in texts
    for sql in (fact, texts, research, files[tg.MODELS_DIR / "marts" / "fct_croi_abstract_tags.sql"]):
        assert '"abstract_text"' not in sql and '"body"' not in sql
    assert "croi" not in research  # a DOI-keyed stack: CROI has no DOI, so it sits beside it, never in it
    for name in ("fct_croi_abstracts", "fct_croi_abstract_texts"):
        schema = files[tg.MODELS_DIR / "marts" / f"{name}.yml"]
        assert f"{name}_one_row_per_page_url" in schema
    research_contract = _contract(_fact_text())
    assert {d.id for d in tg.stacked_datasets(REGISTRY, research_contract)} == ABSTRACTS


def test_a_manifest_with_no_sha256_says_so(tmp_path: Path) -> None:
    lake = _lake(tmp_path)
    manifest = _folder(lake) / "year=2024.manifest.json"
    doc = json.loads(manifest.read_text())
    del doc["sha256"]
    manifest.write_text(json.dumps(doc))
    with pytest.raises(private.PrivateStoreChanged, match="records no sha256"):
        private.complete_partitions(lake, "idweek_abstracts", kind="rows")


def test_the_store_version_is_the_one_the_read_path_cites_when_every_partition_is_complete(
    tmp_path: Path,
) -> None:
    lake = _lake(tmp_path)
    found = private.complete_partitions(lake, "idweek_abstracts", kind="rows")
    _rows_read, manifests, _skipped = private._read_folder(_folder(lake))
    assert not found.left_out
    assert found.version == "private-" + private.PrivateRows([], "local", manifests).version


def test_a_partition_of_the_other_kind_is_never_pinned_or_built(tmp_path: Path) -> None:
    # #768: a store of rows (the abstract indexes) whose partition says it holds the publisher's records, e.g. left
    # from before the store's declared kind changed, is left out of the pin and of an unpinned build alike.
    lake = _lake(tmp_path)
    manifest = _folder(lake) / "year=2024.manifest.json"
    manifest.write_text(json.dumps({**json.loads(manifest.read_text()), "store": "records"}))
    found = private.complete_partitions(lake, "idweek_abstracts", kind="rows")
    assert [p["file"] for p in found.read] == ["year=2025.jsonl"]
    assert found.left_out == ["year=2024"] and found.other_kind == ["year=2024"]
    entry = bm.resolve_inputs(REGISTRY, lake, private_tier=True)["idweek_abstracts"]
    assert entry["partial"] is True and entry["private_store"]["left_out"] == ["year=2024"]
    assert [p["file"] for p in entry["private_store"]["partitions"]] == ["year=2025.jsonl"]
    sql, warning = dbt_raw.private_load_sql(lake, "idweek_abstracts", FIELDS, kind="rows", entry=ENTRY)
    assert (
        warning is not None and "year=2024 hold another kind than its private store holds (rows)" in warning
    )
    assert "year=2024.jsonl" not in sql and "year=2025.jsonl" in sql


def test_a_private_raw_source_without_its_kind_is_not_read(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="is not a kind of private store"):
        dbt_raw.private_load_sql(_lake(tmp_path), "idweek_abstracts", FIELDS, kind="None", entry=ENTRY)
