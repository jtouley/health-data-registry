"""Read health-data-registry's reviewed metadata into graph nodes, edges and text chunks.

Everything here is deterministic parsing of files a maintainer reviews: catalog/*.yaml, contracts/*.odcs.yaml,
semantic/*.yaml and docs/adr/*.md. No language model writes to the graph (the repo's hard rule 9, ADR 0006):
the model only reads the graph at answer time.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml


@dataclass(frozen=True)
class Node:
    label: str
    key: str
    props: dict[str, Any] = field(default_factory=dict, hash=False, compare=False)


@dataclass(frozen=True)
class Edge:
    src_label: str
    src_key: str
    rel: str
    dst_label: str
    dst_key: str
    props: dict[str, Any] = field(default_factory=dict, hash=False, compare=False)


@dataclass(frozen=True)
class Chunk:
    """A passage of reviewed text, embedded for vector search and tied to the node it describes."""

    id: str
    kind: str  # caveat | grain | description | field | metric | adr
    text: str
    about_label: str
    about_key: str
    source: str  # repo-relative path the text came from


@dataclass
class Graph:
    nodes: dict[tuple[str, str], Node] = field(default_factory=dict)
    edges: set[Edge] = field(default_factory=set)
    chunks: list[Chunk] = field(default_factory=list)

    def node(self, label: str, key: str, **props: Any) -> tuple[str, str]:
        k = (label, key)
        if k in self.nodes:
            merged = {**self.nodes[k].props, **{p: v for p, v in props.items() if v is not None}}
            self.nodes[k] = Node(label, key, merged)
        else:
            self.nodes[k] = Node(label, key, {p: v for p, v in props.items() if v is not None})
        return k

    def edge(self, src: tuple[str, str], rel: str, dst: tuple[str, str], **props: Any) -> None:
        self.edges.add(Edge(src[0], src[1], rel, dst[0], dst[1], props))

    def chunk(self, kind: str, text: str, about: tuple[str, str], source: str) -> None:
        text = " ".join(str(text).split())
        if not text:
            return
        cid = f"{about[0]}:{about[1]}:{kind}:{len([c for c in self.chunks if c.about_key == about[1]])}"
        self.chunks.append(Chunk(cid, kind, text, about[0], about[1], source))


def norm(name: str) -> str:
    """The key one condition, pathogen or cause is merged on: case and spacing folded, nothing else."""
    return re.sub(r"\s+", " ", str(name)).strip().lower()


def _load(path: Path) -> Any:
    with path.open(encoding="utf-8") as f:
        return yaml.safe_load(f)


def _alias_names(aliases: Any) -> list[str]:
    out: list[str] = []
    for a in aliases or []:
        if isinstance(a, str):
            out.append(a)
        elif isinstance(a, dict):
            out.extend(str(v) for k, v in a.items() if k in {"alias", "name", "label"} and v)
    return out


def load_catalog(repo: Path, g: Graph) -> None:
    for path in sorted((repo / "catalog").glob("*.yaml")):
        d = _load(path)
        rel = str(path.relative_to(repo))
        years = d.get("years") or {}
        ds = g.node(
            "Dataset",
            d["id"],
            title=d.get("title"),
            grain=d.get("grain"),
            shape=d.get("shape"),
            refresh=d.get("refresh"),
            status=d.get("status"),
            hosting=d.get("hosting"),
            level=d.get("level"),
            country=d.get("country"),
            year_start=years.get("start"),
            year_end=years.get("end"),
            citation=d.get("citation"),
            landing_url=(d.get("source") or {}).get("landing_url"),
            codebook_url=d.get("codebook_url"),
            source_file=rel,
        )
        g.edge(
            ds,
            "PUBLISHED_BY",
            g.node("Publisher", d.get("agency") or "unknown", name=d.get("agency")),
            publisher_detail=d.get("publisher"),
        )
        lic = d.get("licence") or {}
        if lic.get("id"):
            g.edge(
                ds,
                "LICENSED_UNDER",
                g.node(
                    "Licence",
                    lic["id"],
                    redistribution=lic.get("redistribution"),
                    terms_url=lic.get("terms_url"),
                ),
            )
        portal = (d.get("source") or {}).get("portal")
        if portal:
            g.edge(ds, "SERVED_VIA", g.node("Portal", portal, host=(d.get("source") or {}).get("host")))
        for geo in d.get("geography") or []:
            g.edge(ds, "COVERS_GEOGRAPHY", g.node("GeographyLevel", geo))
        for area in d.get("research_areas") or []:
            g.edge(ds, "IN_RESEARCH_AREA", g.node("ResearchArea", area))
        for area in d.get("id_areas") or []:
            g.edge(ds, "IN_ID_AREA", g.node("IDArea", area))

        cond = d.get("conditions") or {}
        for label in cond.get("labels") or []:
            c = g.node("Condition", norm(label), name=label)
            g.edge(ds, "REPORTS", c, as_published=label, dimension=cond.get("dimension"))
        for alias in _alias_names(cond.get("aliases")):
            g.node("Condition", norm(alias), name=alias)
        for gc in (d.get("gbd") or {}).get("causes") or []:
            c = g.node("Condition", norm(gc["condition"]), name=gc["condition"])
            g.edge(ds, "REPORTS", c, as_published=gc["condition"])
            if gc.get("cause"):
                g.edge(
                    c,
                    "ALIGNS_TO_GBD_CAUSE",
                    g.node("GBDCause", norm(gc["cause"]), name=gc["cause"]),
                    dataset=d["id"],
                )
            if gc.get("pathogen"):
                g.edge(c, "CAUSED_BY", g.node("Pathogen", norm(gc["pathogen"]), name=gc["pathogen"]))

        g.chunk("grain", f"{d.get('title')}: {d.get('grain')}", ds, rel)
        for cav in d.get("caveats") or []:
            g.chunk("caveat", f"{d.get('title')} caveat: {cav}", ds, rel)


def load_contracts(repo: Path, g: Graph) -> None:
    for path in sorted((repo / "contracts").glob("*.odcs.yaml")):
        d = _load(path)
        if not isinstance(d, dict) or "schema" not in d:
            continue
        rel = str(path.relative_to(repo))
        ds_id = path.name.removesuffix(".odcs.yaml")
        if ("Dataset", ds_id) not in g.nodes:
            continue
        ct = g.node(
            "Contract",
            rel,
            version=d.get("version"),
            status=d.get("status"),
            standard="ODCS " + str(d.get("apiVersion")),
        )
        g.edge(("Dataset", ds_id), "GOVERNED_BY", ct)
        if d.get("description"):
            desc = d["description"]
            text = " ".join(str(v) for v in desc.values()) if isinstance(desc, dict) else str(desc)
            g.chunk("description", f"{d.get('name')}: {text}", ("Dataset", ds_id), rel)
        for obj in d["schema"]:
            for q in obj.get("quality") or []:
                g.edge(
                    ct,
                    "HAS_RULE",
                    g.node(
                        "QualityRule",
                        f"{ds_id}:{q['id']}",
                        rule_id=q["id"],
                        dimension=q.get("dimension"),
                        severity=q.get("severity"),
                        description=q.get("description"),
                    ),
                )
            for p in obj.get("properties") or []:
                fk = f"{ds_id}.{p['name']}"
                fn = g.node(
                    "Field",
                    fk,
                    name=p["name"],
                    logical_type=p.get("logicalType"),
                    description=p.get("description"),
                    required=p.get("required"),
                )
                g.edge(ct, "DEFINES", fn)
                for q in p.get("quality") or []:
                    g.edge(
                        fn,
                        "HAS_RULE",
                        g.node(
                            "QualityRule",
                            f"{ds_id}:{q['id']}",
                            rule_id=q["id"],
                            dimension=q.get("dimension"),
                            severity=q.get("severity"),
                            description=q.get("description"),
                        ),
                    )
                if p.get("description"):
                    g.chunk(
                        "field", f"{ds_id} column {p['name']}: {p['description']}", ("Dataset", ds_id), rel
                    )


def load_semantic(repo: Path, g: Graph) -> None:
    for path in sorted((repo / "semantic").glob("*.yaml")):
        d = _load(path)
        ds_id = d.get("dataset") or path.stem
        if ("Dataset", ds_id) not in g.nodes:
            continue
        rel = str(path.relative_to(repo))
        for dim in d.get("dimensions") or []:
            g.edge(
                ("Dataset", ds_id),
                "HAS_DIMENSION",
                g.node(
                    "Dimension",
                    f"{ds_id}.{dim['name']}",
                    name=dim["name"],
                    type=dim.get("type"),
                    grain=dim.get("grain"),
                    non_additive=dim.get("non_additive"),
                    non_additive_reason=dim.get("non_additive_reason"),
                    description=dim.get("description"),
                ),
            )
        measures = {}
        for m in d.get("measures") or []:
            measures[m["name"]] = g.node(
                "Measure",
                f"{ds_id}.{m['name']}",
                name=m["name"],
                kind=m.get("kind"),
                unit=m.get("unit"),
                description=m.get("description"),
            )
            g.edge(("Dataset", ds_id), "HAS_MEASURE", measures[m["name"]])
        for m in d.get("metrics") or []:
            mn = g.node(
                "Metric",
                f"{ds_id}.{m['name']}",
                name=m["name"],
                description=m.get("description"),
                aggregation=m.get("aggregation"),
            )
            g.edge(("Dataset", ds_id), "HAS_METRIC", mn)
            if m.get("measure") in measures:
                g.edge(mn, "USES_MEASURE", measures[m["measure"]])
            if m.get("description"):
                g.chunk("metric", f"{ds_id} metric {m['name']}: {m['description']}", ("Dataset", ds_id), rel)


_ADR_LINK = re.compile(r"\((?:\.\./adr/|\./)?(\d{4})-[a-z0-9-]+\.md")


def load_adrs(repo: Path, g: Graph) -> None:
    for path in sorted((repo / "docs" / "adr").glob("[0-9][0-9][0-9][0-9]-*.md")):
        text = path.read_text(encoding="utf-8")
        rel = str(path.relative_to(repo))
        num = path.name[:4]
        title = text.splitlines()[0].lstrip("# ").strip()
        status = re.search(r"\*\*Status:\*\*\s*(.+)", text)
        adr = g.node(
            "ADR", num, title=title, status=status.group(1).strip() if status else None, source_file=rel
        )
        for other in set(_ADR_LINK.findall(text)) - {num}:
            g.edge(adr, "REFERENCES", g.node("ADR", other))
        for section in re.split(r"\n(?=## )", text):
            body = section.strip()
            if body.startswith("## ") and len(body) > 40:
                g.chunk("adr", f"{title}. {body[:1500]}", adr, rel)


def load_all(repo: Path) -> Graph:
    g = Graph()
    load_catalog(repo, g)
    load_contracts(repo, g)
    load_semantic(repo, g)
    load_adrs(repo, g)
    return g


if __name__ == "__main__":
    import collections
    import sys

    graph = load_all(Path(sys.argv[1] if len(sys.argv) > 1 else "../.."))
    print("nodes", collections.Counter(n.label for n in graph.nodes.values()))
    print("edges", collections.Counter(e.rel for e in graph.edges))
    print("chunks", collections.Counter(c.kind for c in graph.chunks))
