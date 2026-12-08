"""load_marts.py on a hand-written DuckDB and manifest: the reference tables become the planning layer."""

from __future__ import annotations

import json
from pathlib import Path

import duckdb
import pytest

from load_marts import load_reference

PLACES_SQL = """
CREATE SCHEMA marts; CREATE SCHEMA reference;
CREATE TABLE marts.dim_place AS SELECT * FROM (VALUES
  ('USA', 'United States', 'nation', NULL, NULL, '00', 'US'),
  ('US-26', 'Michigan', 'state', 'USA', NULL, '26', 'MI'),
  ('US-66', 'Guam', 'state', NULL, 'USA', '66', 'GU')
) t(place_key, place_name, place_level, parent_key, territory_of, fips, postal);
CREATE TABLE marts.dim_dataset_coverage AS SELECT * FROM (VALUES
  ('demo_ds', 'USA', 2022, NULL, true, 'full', 'whole', 'not_stated', 'https://example.org/c', 'every state', '0.1.0'),
  ('demo_ds', 'US-66', 2020, 2021, false, 'full', 'whole', 'not_stated', 'https://example.org/c', 'old', '0.0.1')
) t(dataset_id, place_key, valid_from, valid_to, is_current, coverage_kind, part, denominator, basis_url,
    basis_quote, contract_version);
CREATE TABLE marts.fct_dataset_place_year_coverage AS SELECT * FROM (VALUES
  ('demo_ds', 'US-26', 2022, 'covered'), ('demo_ds', 'US-26', 2023, 'covered'),
  ('demo_ds', 'US-26', 2024, 'not reported')
) t(dataset_id, place_key, year, coverage_status);
"""

CONDITIONS_SQL = """
CREATE SCHEMA marts;
CREATE TABLE marts.dim_condition AS SELECT * FROM (VALUES
  ('demo_ds', 'Methicillin-resistant Staphylococcus aureus', 'Methicillin-resistant Staphylococcus aureus', 'label', NULL, NULL),
  ('demo_ds', 'MRSA', 'Methicillin-resistant Staphylococcus aureus', 'abbreviation', 'codebook', 'MRSA means ...'),
  ('other_ds', 'MRSA', 'Methicillin-resistant Staphylococcus aureus', 'abbreviation', 'codebook', NULL)
) t(dataset, name, label, name_kind, source, quote);
CREATE TABLE marts.dim_condition_link AS SELECT * FROM (VALUES
  ('demo_ds', 'Hepatitis B, acute', 'Hepatitis B, acute, Confirmed', 'related_not_same', 'https://example.org/cd', 'new case definition')
) t(dataset, earlier, later, relation, evidence, note);
"""

MANIFEST = {
    "sources": {
        "source.p.raw.demo_ds": {"source_name": "raw", "name": "demo_ds"},
        "source.p.control_plane.owner_decisions": {"source_name": "control_plane", "name": "owner_decisions"},
    },
    "nodes": {
        "model.p.int_demo": {
            "resource_type": "model",
            "name": "int_demo",
            "fqn": ["p", "intermediate", "int_demo"],
            "depends_on": {"nodes": ["source.p.raw.demo_ds", "source.p.control_plane.owner_decisions"]},
        },
        "model.p.fct_demo": {
            "resource_type": "model",
            "name": "fct_demo",
            "fqn": ["p", "marts", "fct_demo"],
            "schema": "marts",
            "description": "One row per published cell.",
            "columns": {"year": {}, "place_key": {}, "cases": {}},
            "depends_on": {"nodes": ["model.p.int_demo", "model.p.dim_place"]},
        },
        "model.p.dim_place": {
            "resource_type": "model",
            "name": "dim_place",
            "fqn": ["p", "marts", "dim_place"],
            "schema": "marts",
            "columns": {},
            "depends_on": {"nodes": []},
        },
    },
}


@pytest.fixture
def ref(tmp_path: Path):
    places, conds, manifest = tmp_path / "p.duckdb", tmp_path / "c.duckdb", tmp_path / "manifest.json"
    with duckdb.connect(str(places)) as con:
        con.execute(PLACES_SQL)
    with duckdb.connect(str(conds)) as con:
        con.execute(CONDITIONS_SQL)
    manifest.write_text(json.dumps(MANIFEST))
    return load_reference(places, conds, manifest)


def edges(g, rel):
    return {(e.src_key, e.dst_key): e.props for e in g.edges if e.rel == rel}


def test_place_hierarchy(ref):
    assert ref.nodes[("Place", "US-26")].props["name"] == "Michigan"
    assert ("US-26", "USA") in edges(ref, "PART_OF")
    assert ("US-66", "USA") in edges(ref, "TERRITORY_OF")


def test_only_current_coverage_declarations(ref):
    declared = edges(ref, "DECLARES_COVERAGE")
    assert set(declared) == {("demo_ds", "USA")}
    assert declared[("demo_ds", "USA")]["basis_quote"] == "every state"


def test_year_coverage_grouped_by_status(ref):
    props = edges(ref, "COVERAGE")[("demo_ds", "US-26")]
    assert props == {"covered_years": [2022, 2023], "not_reported_years": [2024]}


def test_alias_names_its_label_for_the_declaring_datasets_only(ref):
    name_for = edges(ref, "NAME_FOR")
    props = name_for[("mrsa", "methicillin-resistant staphylococcus aureus")]
    assert props["kind"] == "abbreviation"
    assert props["datasets"] == ["demo_ds", "other_ds"]
    assert (
        "Alias",
        "methicillin-resistant staphylococcus aureus",
    ) not in ref.nodes  # a label is not an alias


def test_case_definition_change_is_not_a_synonym(ref):
    assert ("hepatitis b, acute", "hepatitis b, acute, confirmed") in edges(ref, "RELATED_NOT_SAME")
    assert not any(e.rel in {"SAME_AS", "ALIAS_OF"} for e in ref.edges)


def test_mart_lineage_to_raw_sources_only(ref):
    assert set(edges(ref, "BUILT_FROM")) == {("fct_demo", "demo_ds")}
    assert ("fct_demo", "dim_place") in edges(ref, "JOINS")
    m = ref.nodes[("Mart", "fct_demo")].props
    assert m["relation"] == "marts.fct_demo"
    assert m["place_columns"] == ["place_key"] and m["time_columns"] == ["year"]
    assert ("Mart", "int_demo") not in ref.nodes
