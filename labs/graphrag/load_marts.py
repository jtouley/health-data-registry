"""Add the registry's dbt reference tables to the graph as a planning layer: the graph plans, DuckDB executes.

    uv run python load_marts.py --places-db PLACES.duckdb --conditions-db CONDITIONS.duckdb --manifest manifest.json

Inputs are the outputs of `make transform` (dbt build on the synthetic fixtures in tests/fixtures/transform), never
a second definition written here:

  dim_place                        Place nodes and their hierarchy (PART_OF, TERRITORY_OF)
  dim_dataset_coverage             what a dataset's contract declares it covers: Dataset -DECLARES_COVERAGE-> Place,
                                   with the basis URL and quote
  fct_dataset_place_year_coverage  per place and year, the coverage status: Dataset -COVERAGE-> Place, years by status
  dim_condition                    reviewed other names for a publisher label (abbreviation, organism, other name):
                                   Alias -NAME_FOR-> Condition, only for the datasets that declare it
  dim_condition_link               labels a publisher changed (a new case definition): Condition -RELATED_NOT_SAME->
                                   Condition, which says the two must not be added together
  manifest.json (marts)            Mart nodes with grain and columns, BUILT_FROM the datasets they read

Fact rows stay in DuckDB with their provenance; the graph holds only what a question needs to be routed and
planned. No model writes any of this (hard rule 9).
"""

from __future__ import annotations

import argparse
import json
import re
from collections import defaultdict
from pathlib import Path
from typing import Any

import duckdb

from load_sources import Graph, norm

PLACE_COLUMNS = {
    "place",
    "place_key",
    "state",
    "county",
    "fips",
    "location",
    "country",
    "region",
    "jurisdiction",
}
TIME_COLUMNS = {"year", "mmwr_year", "week", "mmwr_week", "week_ending_date", "season", "period"}


def _rows(con: duckdb.DuckDBPyConnection, table: str) -> list[dict[str, Any]]:
    schema = con.execute(
        "SELECT table_schema FROM information_schema.tables WHERE table_name = ? ORDER BY table_schema LIMIT 1",
        [table],
    ).fetchone()
    if schema is None:
        raise SystemExit(
            f"{table} is not in this DuckDB file: run `make transform` on a branch that builds it"
        )
    cur = con.execute(f'SELECT * FROM "{schema[0]}"."{table}"')  # noqa: S608 - names from information_schema
    cols = [d[0] for d in cur.description]
    return [dict(zip(cols, r, strict=True)) for r in cur.fetchall()]


def load_places(con: duckdb.DuckDBPyConnection, g: Graph) -> None:
    for r in _rows(con, "dim_place"):
        p = g.node(
            "Place",
            r["place_key"],
            name=r["place_name"],
            level=r["place_level"],
            fips=r.get("fips"),
            postal=r.get("postal"),
        )
        if r.get("parent_key"):
            g.edge(p, "PART_OF", g.node("Place", r["parent_key"]))
        if r.get("territory_of"):
            g.edge(p, "TERRITORY_OF", g.node("Place", r["territory_of"]))


def load_coverage(con: duckdb.DuckDBPyConnection, g: Graph) -> None:
    for r in _rows(con, "dim_dataset_coverage"):
        if not r.get("is_current"):
            continue
        g.edge(
            g.node("Dataset", r["dataset_id"]),
            "DECLARES_COVERAGE",
            g.node("Place", r["place_key"]),
            kind=r["coverage_kind"],
            part=r["part"],
            valid_from=r["valid_from"],
            valid_to=r.get("valid_to"),
            denominator=r["denominator"],
            basis_url=r["basis_url"],
            basis_quote=r["basis_quote"],
            contract_version=r["contract_version"],
        )
    years: dict[tuple[str, str], dict[str, list[int]]] = defaultdict(lambda: defaultdict(list))
    for r in _rows(con, "fct_dataset_place_year_coverage"):
        years[(r["dataset_id"], r["place_key"])][r["coverage_status"]].append(int(r["year"]))
    for (ds, place), by_status in years.items():
        props = {
            f"{re.sub(r'[^a-z0-9]+', '_', status.lower())}_years": sorted(set(ys))
            for status, ys in by_status.items()
        }
        g.edge(g.node("Dataset", ds), "COVERAGE", g.node("Place", place), **props)


def load_condition_names(con: duckdb.DuckDBPyConnection, g: Graph) -> None:
    names: dict[tuple[str, str], dict[str, Any]] = {}
    for r in _rows(con, "dim_condition"):
        label = g.node("Condition", norm(r["label"]), name=r["label"])
        g.edge(g.node("Dataset", r["dataset"]), "REPORTS", label, as_published=r["label"])
        if r["name_kind"] == "label":
            continue
        key = (norm(r["name"]), norm(r["label"]))
        entry = names.setdefault(
            key, {"name": r["name"], "kind": r["name_kind"], "datasets": set(), "quotes": set()}
        )
        entry["datasets"].add(r["dataset"])
        if r.get("quote"):
            entry["quotes"].add(str(r["quote"]))
        entry["source"] = r.get("source")
    for (alias_key, label_key), e in names.items():
        a = g.node("Alias", alias_key, name=e["name"])
        g.edge(
            a,
            "NAME_FOR",
            ("Condition", label_key),
            kind=e["kind"],
            datasets=sorted(e["datasets"]),
            source=e["source"],
            quote=" | ".join(sorted(e["quotes"]))[:500] or None,
        )


def load_condition_links(con: duckdb.DuckDBPyConnection, g: Graph) -> None:
    for r in _rows(con, "dim_condition_link"):
        rel = str(r["relation"]).upper()
        if not re.fullmatch(r"[A-Z_]+", rel):
            raise SystemExit(f"unexpected relation {r['relation']!r} in dim_condition_link")
        g.edge(
            g.node("Condition", norm(r["earlier"]), name=r["earlier"]),
            rel,
            g.node("Condition", norm(r["later"]), name=r["later"]),
            dataset=r["dataset"],
            evidence=r["evidence"],
            note=r.get("note"),
        )


def load_marts(manifest: dict[str, Any], g: Graph) -> None:
    nodes = manifest["nodes"]
    sources = manifest["sources"]

    def upstream_datasets(uid: str, seen: set[str]) -> set[str]:
        out: set[str] = set()
        for dep in nodes.get(uid, {}).get("depends_on", {}).get("nodes", []):
            if dep in seen:
                continue
            seen.add(dep)
            if dep in sources and sources[dep]["source_name"] == "raw":
                out.add(sources[dep]["name"])
            elif dep in nodes:
                out |= upstream_datasets(dep, seen)
        return out

    for uid, n in nodes.items():
        if n["resource_type"] != "model" or "marts" not in n["fqn"]:
            continue
        cols = list(n["columns"])
        m = g.node(
            "Mart",
            n["name"],
            name=n["name"],
            relation=f"{n['schema']}.{n['name']}",
            grain=(n.get("description") or "").strip()[:800] or None,
            columns=cols,
            place_columns=[c for c in cols if c in PLACE_COLUMNS],
            time_columns=[c for c in cols if c in TIME_COLUMNS],
        )
        for ds in sorted(upstream_datasets(uid, set())):
            g.edge(m, "BUILT_FROM", g.node("Dataset", ds))
        for dep in n["depends_on"]["nodes"]:
            dn = nodes.get(dep)
            if dn and dn["resource_type"] == "model" and "marts" in dn["fqn"]:
                g.edge(m, "JOINS", g.node("Mart", dn["name"]))


def load_reference(places_db: Path, conditions_db: Path, manifest: Path) -> Graph:
    g = Graph()
    with duckdb.connect(str(places_db), read_only=True) as con:
        load_places(con, g)
        load_coverage(con, g)
    with duckdb.connect(str(conditions_db), read_only=True) as con:
        load_condition_names(con, g)
        load_condition_links(con, g)
    load_marts(json.loads(manifest.read_text(encoding="utf-8")), g)
    return g


def main() -> None:
    from build_graph import create_schema, driver, write_graph

    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument(
        "--places-db", type=Path, required=True, help="DuckDB with dim_place and the coverage tables"
    )
    ap.add_argument("--conditions-db", type=Path, required=True, help="DuckDB with dim_condition(_link)")
    ap.add_argument("--manifest", type=Path, required=True, help="dbt target/manifest.json")
    args = ap.parse_args()
    g = load_reference(args.places_db, args.conditions_db, args.manifest)
    with driver() as drv:
        create_schema(drv, {n.label for n in g.nodes.values()})
        write_graph(drv, g)
    counts: dict[str, int] = defaultdict(int)
    for n in g.nodes.values():
        counts[n.label] += 1
    rels: dict[str, int] = defaultdict(int)
    for e in g.edges:
        rels[e.rel] += 1
    print("nodes:", dict(counts), "\nrelationships:", dict(rels))


if __name__ == "__main__":
    main()
