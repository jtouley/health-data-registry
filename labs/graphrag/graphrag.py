"""GraphRAG over the health-data-registry knowledge graph, next to a plain vector-RAG baseline.

    uv run python graphrag.py "Which sources report carbapenem-resistant Klebsiella by state?"
    uv run python graphrag.py --answer "..."     # also asks Claude (needs ANTHROPIC_API_KEY or `ant auth login`)

The question this answers is "which datasets can answer this, and what must I know before reading them" (routing
and governed context), not the numbers themselves: those come from the registry's own MCP tools.

Retrieval, in order:
  1. vector search over reviewed text chunks (caveats, grain, column and metric descriptions, ADR sections);
  2. entity linking: full-text match of the question against Condition, Pathogen, GBD cause and Dataset names;
  3. graph expansion: from each linked entity to the datasets that report it (Condition <-REPORTS- Dataset,
     Pathogen <-CAUSED_BY- Condition, GBD cause <-ALIGNS_TO_GBD_CAUSE- Condition), and geography levels named
     in the question;
  4. a fact card per ranked dataset, assembled from the graph (publisher, licence, years, geography, metrics,
     non-additive dimensions, caveats), with the path that put it there;
  5. a query plan (`--plan`): for the places and years the question names, what each dataset's contract declares
     it covers and in which years, and which dbt mart to read with which place and time columns. The graph plans;
     DuckDB executes.

The vector step reads either store (`--store neo4j|lance`, vector_store.py); everything after it is the graph.
"""

from __future__ import annotations

import argparse
import json
import re
from dataclasses import dataclass, field

from neo4j import Driver

from build_graph import driver
from embed import embed_query
from vector_store import Neo4jStore, VectorStore
from vector_store import store as open_store

STOP = set(
    [
        "a",
        "an",
        "and",
        "are",
        "by",
        "can",
        "cases",
        "case",
        "count",
        "counts",
        "data",
        "dataset",
        "datasets",
        "did",
        "do",
        "does",
        "each",
        "for",
        "from",
        "has",
        "have",
        "how",
        "i",
        "in",
        "is",
        "it",
        "its",
        "me",
        "my",
        "of",
        "on",
        "or",
        "over",
        "per",
        "rate",
        "rates",
        "show",
        "since",
        "source",
        "sources",
        "than",
        "that",
        "the",
        "their",
        "there",
        "these",
        "this",
        "to",
        "us",
        "use",
        "was",
        "were",
        "what",
        "when",
        "where",
        "which",
        "who",
        "with",
        "year",
        "years",
    ]
)
GEO_WORDS = {
    "county": "county",
    "counties": "county",
    "state": "state",
    "states": "state",
    "national": "nation",
    "nation": "nation",
    "nationally": "nation",
    "country": "country",
    "countries": "country",
    "global": "world",
    "region": "region",
    "regions": "region",
    "city": "city",
    "hospital": "surveillance_sites",
}


@dataclass
class Hit:
    dataset: str
    score: float = 0.0
    why: list[str] = field(default_factory=list)


def _lucene_terms(question: str) -> str:
    words = [
        w for w in re.findall(r"[A-Za-z0-9][A-Za-z0-9.\-]+", question) if w.lower() not in STOP and len(w) > 2
    ]
    esc = [re.sub(r'([+\-!(){}\[\]^"~*?:\\/]|&&|\|\|)', r"\\\1", w) for w in words]
    return " OR ".join(esc)


def vector_search(drv: Driver, question: str, k: int = 12, store: VectorStore | None = None) -> list[dict]:
    return (store or Neo4jStore(drv)).search(embed_query(question), k)


def vector_rag(drv: Driver, question: str, k: int = 12, store: VectorStore | None = None) -> list[Hit]:
    """Baseline: rank datasets by the summed similarity of their chunks in the top k."""
    hits: dict[str, Hit] = {}
    for r in vector_search(drv, question, k, store):
        if r["about_label"] != "Dataset":
            continue
        h = hits.setdefault(r["about_key"], Hit(r["about_key"]))
        h.score += r["score"]
        h.why.append(f"text match ({r['kind']}, {r['score']:.2f})")
    return sorted(hits.values(), key=lambda h: -h.score)


def _words(text: str) -> str:
    return " ".join(re.findall(r"[a-z0-9]+", text.lower()))


def alias_in_question(alias: str, question: str) -> bool:
    """The whole alias, word for word, appears in the question (case and punctuation ignored)."""
    return re.search(rf"\b{re.escape(_words(alias))}\b", _words(question)) is not None


def link_entities(drv: Driver, question: str, min_rel: float = 0.6) -> list[dict]:
    terms = _lucene_terms(question)
    if not terms:
        return []
    with drv.session() as s:
        rows = s.run(
            "CALL db.index.fulltext.queryNodes('entity_names', $q) YIELD node, score "
            "RETURN labels(node)[0] AS label, node.key AS key, coalesce(node.name, node.title, node.key) AS name, score "
            "LIMIT 25",
            q=terms,
        ).data()
    # An alias is a fixed name (an abbreviation or other name a publisher's label is known by), so it links only
    # when the whole name is in the question: "measles" alone is not "German measles".
    rows = [r for r in rows if r["label"] != "Alias" or alias_in_question(r["name"], question)]
    if not rows:
        return []
    top = rows[0]["score"]
    return [r for r in rows if r["score"] >= min_rel * top]


EXPAND = {
    "Condition": "MATCH (d:Dataset)-[r:REPORTS]->(e:Condition {key: $key}) "
    "RETURN d.key AS ds, 'reports ' + coalesce(r.as_published, e.name) AS path",
    "Pathogen": "MATCH (d:Dataset)-[r:REPORTS]->(c:Condition)-[:CAUSED_BY]->(e:Pathogen {key: $key}) "
    "RETURN d.key AS ds, 'reports ' + r.as_published + ' (pathogen ' + e.name + ')' AS path",
    "GBDCause": "MATCH (d:Dataset)-[r:REPORTS]->(c:Condition)-[:ALIGNS_TO_GBD_CAUSE]->(e:GBDCause {key: $key}) "
    "RETURN DISTINCT d.key AS ds, 'reports ' + r.as_published + ', aligned to GBD cause ' + e.name AS path",
    "Alias": "MATCH (e:Alias {key: $key})-[n:NAME_FOR]->(c:Condition)<-[r:REPORTS]-(d:Dataset) "
    "WHERE d.key IN n.datasets "
    "RETURN DISTINCT d.key AS ds, e.name + ' (' + n.kind + ') for ' + coalesce(r.as_published, c.name) AS path",
    "Dataset": "MATCH (d:Dataset {key: $key}) RETURN d.key AS ds, 'named in the question' AS path",
    "Publisher": "MATCH (d:Dataset)-[:PUBLISHED_BY]->(e:Publisher {key: $key}) "
    "RETURN d.key AS ds, 'published by ' + e.key AS path",
}
WEIGHT = {"Alias": 1.0, "Condition": 1.0, "Pathogen": 0.8, "GBDCause": 0.4, "Dataset": 1.0, "Publisher": 0.3}


def graph_rag(
    drv: Driver, question: str, k: int = 12, store: VectorStore | None = None
) -> tuple[list[Hit], list[dict]]:
    hits = {h.dataset: h for h in vector_rag(drv, question, k, store)}
    linked = link_entities(drv, question)
    with drv.session() as s:
        for ent in linked:
            rel = ent["score"] / linked[0]["score"]
            for row in s.run(EXPAND[ent["label"]], key=ent["key"]).data():
                h = hits.setdefault(row["ds"], Hit(row["ds"]))
                h.score += WEIGHT[ent["label"]] * rel
                h.why.append(f"graph: {row['path']}")
        geos = {GEO_WORDS[w] for w in re.findall(r"[a-z]+", question.lower()) if w in GEO_WORDS}
        if geos:
            for row in s.run(
                "MATCH (d:Dataset)-[:COVERS_GEOGRAPHY]->(g:GeographyLevel) WHERE g.key IN $g AND d.key IN $ds "
                "RETURN d.key AS ds, g.key AS geo",
                g=sorted(geos),
                ds=list(hits),
            ).data():
                hits[row["ds"]].score += 0.25
                hits[row["ds"]].why.append(f"graph: covers {row['geo']}")
    return sorted(hits.values(), key=lambda h: -h.score), linked


def fact_cards(drv: Driver, datasets: list[str]) -> list[dict]:
    with drv.session() as s:
        return s.run(
            """
            UNWIND $ds AS id
            MATCH (d:Dataset {key: id})
            OPTIONAL MATCH (d)-[:PUBLISHED_BY]->(p:Publisher)
            OPTIONAL MATCH (d)-[:LICENSED_UNDER]->(l:Licence)
            CALL (d) { OPTIONAL MATCH (d)-[:COVERS_GEOGRAPHY]->(g) RETURN collect(DISTINCT g.key) AS geography }
            CALL (d) { OPTIONAL MATCH (d)-[r:REPORTS]->(c:Condition)
                       RETURN collect(DISTINCT r.as_published)[..12] AS conditions }
            CALL (d) { OPTIONAL MATCH (d)-[:HAS_METRIC]->(m) RETURN collect(m.name)[..8] AS metrics }
            CALL (d) { OPTIONAL MATCH (d)-[:HAS_DIMENSION]->(x) WHERE x.non_additive
                       RETURN collect(x.name + ': ' + x.non_additive_reason)[..6] AS never_add_across }
            CALL (d) { OPTIONAL MATCH (c:Chunk {kind: 'caveat'})-[:DESCRIBES]->(d) RETURN collect(c.text)[..6] AS caveats }
            CALL (d) { OPTIONAL MATCH (d)-[:REPORTS]->(:Condition)-[:ALIGNS_TO_GBD_CAUSE]->(gc)
                       RETURN collect(DISTINCT gc.name) AS gbd_causes }
            RETURN d.key AS id, d.title AS title, p.key AS publisher, l.key AS licence,
                   l.redistribution AS redistributable, d.year_start AS year_start, d.year_end AS year_end,
                   d.status AS contract_status, d.landing_url AS url, d.grain AS grain, geography, conditions,
                   gbd_causes, metrics, never_add_across, caveats
            """,
            ds=datasets,
        ).data()


def named_places(drv: Driver, question: str) -> list[dict]:
    """Places from dim_place whose full name appears in the question as whole words, longest first, so
    "West Virginia" is not also read as "Virginia"."""
    with drv.session() as s:
        places = s.run(
            "MATCH (p:Place) WHERE p.name IS NOT NULL RETURN p.key AS key, p.name AS name, p.level AS level"
        ).data()
    text = question.lower()
    found = []
    for p in sorted(places, key=lambda p: -len(p["name"])):
        pat = r"\b" + re.escape(p["name"].lower()) + r"\b"
        if re.search(pat, text):
            found.append(p)
            text = re.sub(pat, " ", text)
    return found


def plan(drv: Driver, question: str, datasets: list[str]) -> dict:
    """What to read and where, for the places and years the question names; no numbers. Coverage comes from the
    contracts' declarations (dim_dataset_coverage) and the per-year statuses dbt computed from them; a place
    with no declaration is reported as not declared, which is not the same as not covered."""
    places = named_places(drv, question)
    years = sorted({int(y) for y in re.findall(r"\b(?:19|20)\d{2}\b", question)})
    with drv.session() as s:
        rows = s.run(
            """
            UNWIND $ds AS id
            MATCH (d:Dataset {key: id})
            CALL (d) { OPTIONAL MATCH (m:Mart)-[:BUILT_FROM]->(d)
                       RETURN collect({mart: m.relation, place_columns: m.place_columns,
                                       time_columns: m.time_columns}) AS marts }
            CALL (d) { UNWIND $places AS pk
                       MATCH (p:Place {key: pk})
                       OPTIONAL MATCH (d)-[c:DECLARES_COVERAGE]->(anc:Place)
                         WHERE anc = p OR (p)-[:PART_OF*1..3]->(anc)
                       OPTIONAL MATCH (d)-[y:COVERAGE]->(p)
                       RETURN collect({place: p.name, declared: c IS NOT NULL, kind: c.kind, part: c.part,
                                       via: CASE WHEN anc <> p THEN anc.name END, basis: c.basis_quote,
                                       years: properties(y)}) AS coverage }
            RETURN d.key AS dataset, marts, coverage
            """,
            ds=datasets,
            places=[p["key"] for p in places],
        ).data()
    for r in rows:
        r["marts"] = [m for m in r["marts"] if m["mart"]]
        for c in r["coverage"]:
            yrs = c.pop("years") or {}
            c["years_by_status"] = {k.removesuffix("_years"): v for k, v in yrs.items()}
            if years and yrs:
                c["asked_years"] = {
                    y: next((k.removesuffix("_years") for k, v in yrs.items() if y in v), "no row")
                    for y in years
                }
    return {"places": [p["name"] for p in places], "years": years, "datasets": rows}


SYSTEM = """You route clinician-researchers to public infectious-disease datasets, using only the fact cards given.
Name the datasets that can answer the question, best first, each with one line on why and the caveats that
matter for this question. Say plainly when none fits. Cite each dataset by its id in square brackets, e.g.
[cdc_nhsn_ar_hai]. Do not state any count, rate or percent: the numbers come from the registry's own tools."""


def answer(question: str, cards: list[dict]) -> str:
    import anthropic

    client = anthropic.Anthropic()
    response = client.beta.messages.create(
        model="claude-opus-5-5",
        max_tokens=4000,
        betas=["server-side-fallback-2026-07-01"],
        fallbacks="default",
        output_config={"effort": "low"},
        system=SYSTEM,
        messages=[
            {"role": "user", "content": f"Fact cards:\n{json.dumps(cards, indent=1)}\n\nQuestion: {question}"}
        ],
    )
    if response.stop_reason == "refusal":
        return "The model declined to answer this question."
    return "".join(b.text for b in response.content if b.type == "text")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("question")
    ap.add_argument("--top", type=int, default=5)
    ap.add_argument("--answer", action="store_true", help="also ask Claude for a routed answer")
    ap.add_argument("--plan", action="store_true", help="also print the query plan for the top datasets")
    ap.add_argument("--store", default="neo4j", choices=["neo4j", "lance"], help="vector store for step 1")
    args = ap.parse_args()
    with driver() as drv:
        vs = open_store(args.store, drv)
        base = vector_rag(drv, args.question, store=vs)
        ranked, linked = graph_rag(drv, args.question, store=vs)
        print("Linked entities:", ", ".join(f"{e['label']}:{e['name']}" for e in linked) or "none")
        print("\nVector RAG:", [h.dataset for h in base[: args.top]])
        print("GraphRAG:  ", [h.dataset for h in ranked[: args.top]])
        print()
        for h in ranked[: args.top]:
            print(f"{h.score:5.2f}  {h.dataset}")
            for w in dict.fromkeys(h.why):
                print(f"         - {w}")
        if args.plan:
            print(
                "\nPlan:",
                json.dumps(plan(drv, args.question, [h.dataset for h in ranked[: args.top]]), indent=1),
            )
        if args.answer:
            print("\n" + answer(args.question, fact_cards(drv, [h.dataset for h in ranked[: args.top]])))


if __name__ == "__main__":
    main()
