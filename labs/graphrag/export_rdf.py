"""Export the same graph as RDF: an OWL ontology (classes, object and datatype properties with domains and
ranges) and the instance data in Turtle, then check both with a SPARQL query.

    uv run python export_rdf.py --repo ../.. --out rdf/

Writes rdf/ontology.ttl and rdf/graph.ttl. Text chunks and embeddings stay in Neo4j; RDF carries the entities and
relationships, so the same knowledge can be loaded into a triple store such as Stardog or GraphDB.
"""

from __future__ import annotations

import argparse
import re
from pathlib import Path
from urllib.parse import quote

from rdflib import RDF, RDFS, XSD, Graph, Literal, Namespace, URIRef
from rdflib.namespace import DCTERMS, OWL

from load_sources import load_all

HDR = Namespace("https://w3id.org/health-data-registry/ontology#")
ID = Namespace("https://w3id.org/health-data-registry/id/")

CLASS_DOCS = {
    "Dataset": "A catalogued public dataset the registry serves, with one reviewed contract.",
    "Publisher": "The agency that publishes a dataset.",
    "Licence": "The terms a dataset is published under; they decide whether it may be mirrored.",
    "Portal": "The kind of publisher API a dataset is fetched from.",
    "GeographyLevel": "A level of place a dataset reports at (nation, state, county, ...).",
    "ResearchArea": "A research area of the registry (infectious disease, covariate, ...).",
    "IDArea": "An infectious-disease area (HAIs and AMR, respiratory, vaccine-preventable, ...).",
    "Condition": "A condition label exactly as a publisher uses it.",
    "GBDCause": "A cause in the IHME Global Burden of Disease cause list.",
    "Pathogen": "A pathogen as named in GBD's pathogen list.",
    "Contract": "An ODCS v3 data contract for one dataset.",
    "Field": "A column a contract declares.",
    "QualityRule": "An ODCS quality rule, run as a dbt test.",
    "Dimension": "A semantic-model dimension of a dataset.",
    "Measure": "A semantic-model measure of a dataset.",
    "Metric": "A semantic-model metric: a measure with fixed filters.",
    "ADR": "An architecture decision record of the registry.",
}


def camel(rel: str) -> str:
    parts = rel.lower().split("_")
    return parts[0] + "".join(p.title() for p in parts[1:])


def iri(label: str, key: str) -> URIRef:
    return ID[f"{label.lower()}/{quote(key, safe='')}"]


def build(repo: Path) -> tuple[Graph, Graph]:
    g = load_all(repo)
    onto, data = Graph(), Graph()
    for gr in (onto, data):
        gr.bind("hdr", HDR)
        gr.bind("hdrid", ID)
        gr.bind("owl", OWL)
        gr.bind("dct", DCTERMS)

    onto.add((URIRef(str(HDR).rstrip("#")), RDF.type, OWL.Ontology))
    onto.add((URIRef(str(HDR).rstrip("#")), RDFS.label, Literal("health-data-registry metadata ontology")))
    for label, doc in CLASS_DOCS.items():
        onto.add((HDR[label], RDF.type, OWL.Class))
        onto.add((HDR[label], RDFS.label, Literal(label)))
        onto.add((HDR[label], RDFS.comment, Literal(doc)))

    domains: dict[str, tuple[set[str], set[str]]] = {}
    for e in g.edges:
        d, r = domains.setdefault(e.rel, (set(), set()))
        d.add(e.src_label)
        r.add(e.dst_label)
        data.add((iri(e.src_label, e.src_key), HDR[camel(e.rel)], iri(e.dst_label, e.dst_key)))
    for rel, (dom, rng) in domains.items():
        p = HDR[camel(rel)]
        onto.add((p, RDF.type, OWL.ObjectProperty))
        onto.add((p, RDFS.label, Literal(rel.lower().replace("_", " "))))
        # One class each way becomes rdfs:domain / rdfs:range; several stay unstated rather than inventing a union.
        if len(dom) == 1:
            onto.add((p, RDFS.domain, HDR[next(iter(dom))]))
        if len(rng) == 1:
            onto.add((p, RDFS.range, HDR[next(iter(rng))]))
    # A pathogen-to-condition inverse, so a reasoner can go either way.
    onto.add((HDR.causes, RDF.type, OWL.ObjectProperty))
    onto.add((HDR.causes, OWL.inverseOf, HDR.causedBy))

    seen_props: set[str] = set()
    for n in g.nodes.values():
        s = iri(n.label, n.key)
        data.add((s, RDF.type, HDR[n.label]))
        data.add((s, DCTERMS.identifier, Literal(n.key)))
        name = n.props.get("title") or n.props.get("name")
        if name:
            data.add((s, RDFS.label, Literal(name)))
        for k, v in n.props.items():
            if k in {"title", "name"} or v is None:
                continue
            prop = HDR[re.sub(r"_(\w)", lambda m: m.group(1).upper(), k)]
            if k not in seen_props:
                seen_props.add(k)
                onto.add((prop, RDF.type, OWL.DatatypeProperty))
            if isinstance(v, bool):
                data.add((s, prop, Literal(v, datatype=XSD.boolean)))
            elif isinstance(v, int):
                data.add((s, prop, Literal(v, datatype=XSD.integer)))
            else:
                data.add((s, prop, Literal(str(v))))
    return onto, data


SPARQL = """
PREFIX hdr: <https://w3id.org/health-data-registry/ontology#>
PREFIX rdfs: <http://www.w3.org/2000/01/rdf-schema#>
SELECT ?pathogen ?dataset ?condition WHERE {
  ?ds a hdr:Dataset ; rdfs:label ?dataset ; hdr:reports ?c .
  ?c rdfs:label ?condition ; hdr:causedBy ?p .
  ?p rdfs:label ?pathogen .
} ORDER BY ?pathogen ?dataset
"""


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--repo", default="../..")
    ap.add_argument("--out", default="rdf")
    args = ap.parse_args()
    onto, data = build(Path(args.repo))
    out = Path(args.out)
    out.mkdir(exist_ok=True)
    for gr, name in ((onto, "ontology.ttl"), (data, "graph.ttl")):
        (out / name).write_text(gr.serialize(format="turtle").rstrip("\n") + "\n", encoding="utf-8")
    print(f"ontology: {len(onto)} triples, graph: {len(data)} triples -> {out}/")
    print("\nSPARQL: datasets reporting a condition, by the pathogen behind it")
    for row in (onto + data).query(SPARQL):
        print(f"  {row.pathogen:28} {row.dataset[:60]:62} {row.condition}")


if __name__ == "__main__":
    main()
