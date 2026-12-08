# GraphRAG over health-data-registry

A Neo4j knowledge graph built from this repo's reviewed metadata (catalog entries, ODCS data contracts, dbt-style
semantic models and ADRs), with graph-based retrieval (GraphRAG), a retrieval eval against plain vector RAG, an
OWL/RDF export and a read-only MCP server.

It answers the routing question that comes before the numbers: *which public datasets can answer this, and what
must I know before reading them?* The numbers themselves stay with the registry's own MCP tools.

> A lab on a `wip/` branch, not part of the registry: it has its own `pyproject.toml`, touches nothing under
> `src/`, and isn't covered by the repo's CI, review round or go-live gate.

## Results

24 routing questions in clinicians' wording, gold datasets written by hand from the catalog
([eval/questions.yaml](eval/questions.yaml), per-question table in [eval/results.md](eval/results.md)):

| Method | recall@5 | hit@1 | MRR |
|---|---|---|---|
| Vector RAG (chunks only) | 0.84 | 0.88 | 0.91 |
| GraphRAG (chunks + entity linking + graph expansion) | **0.98** | 0.88 | 0.92 |

The difference is one pattern. NNDSS Weekly reports 138 conditions in one table, so no single passage about it is
very similar to a question about one of them, and vector search misses it for tuberculosis, salmonella, syphilis,
pneumococcal disease and Zika. The graph reaches it in one hop: `(:Condition {name: "Zika virus disease,
non-congenital"})<-[:REPORTS]-(:Dataset)`. The same holds through pathogens: a question about *Staphylococcus
aureus* reaches NHSN's MRSA phenotype via `(:Pathogen)<-[:CAUSED_BY]-(:Condition)<-[:REPORTS]-(:Dataset)`.

GraphRAG was worse on one question (conference abstracts: 0.50 vs 0.75), where graph boosts for other datasets
pushed two abstract registries out of the top 5.

**Read these numbers with care.** I wrote both the questions and the retrieval, the gold sets come from the same
catalog the graph is built from, and there is no held-out set. It shows the mechanism, not a general result.

## What's in the graph

2,078 nodes and 2,629 relationships from 32 datasets, all parsed deterministically from files a maintainer
reviews. No model writes to the graph (hard rule 9, [ADR 0006](../../docs/adr/0006-no-llm-extraction.md)); the
model only reads it at answer time.

```mermaid
graph LR
  D[Dataset] -->|PUBLISHED_BY| P[Publisher]
  D -->|LICENSED_UNDER| L[Licence]
  D -->|COVERS_GEOGRAPHY| G[GeographyLevel]
  D -->|IN_ID_AREA| A[IDArea]
  D -->|REPORTS| C[Condition]
  C -->|CAUSED_BY| PA[Pathogen]
  C -->|ALIGNS_TO_GBD_CAUSE| GC[GBDCause]
  D -->|GOVERNED_BY| K[Contract]
  K -->|DEFINES| F[Field]
  K -->|HAS_RULE| Q[QualityRule]
  F -->|HAS_RULE| Q
  D -->|HAS_METRIC| M[Metric] -->|USES_MEASURE| ME[Measure]
  D -->|HAS_DIMENSION| DI[Dimension]
  CH[Chunk + embedding] -->|DESCRIBES| D
  CH -->|DESCRIBES| ADR[ADR] -->|REFERENCES| ADR
```

| Source | Becomes |
|---|---|
| `catalog/*.yaml` | Dataset, Publisher, Licence, Portal, GeographyLevel, research and ID areas; Condition from `conditions.labels` and `gbd.causes`, with GBDCause and Pathogen; grain and caveat chunks |
| `contracts/*.odcs.yaml` | Contract, Field (451 columns), QualityRule (243, with ODCS dimension and severity); description and column chunks |
| `semantic/*.yaml` | Dimension (with `non_additive` and the reason), Measure, Metric; metric chunks |
| `docs/adr/*.md` | ADR with status and the ADRs it links to; one chunk per section |

888 text chunks are embedded locally (`BAAI/bge-small-en-v1.5`, ONNX, no API key) into a Neo4j vector index;
condition, pathogen, cause, dataset and publisher names go into a full-text index for entity linking.

## How retrieval works

[graphrag.py](graphrag.py):

1. **Vector search** over the chunks (this alone is the baseline).
2. **Entity linking:** Lucene full-text match of the question against Condition, Pathogen, GBDCause, Dataset and
   Publisher names.
3. **Graph expansion** from each linked entity to the datasets behind it, weighted by entity type, plus a boost for
   datasets at a geography level the question names ("by county", "by state").
4. **Fact cards** assembled from the graph for the top datasets: publisher, licence and whether it may be
   redistributed, years, geography, conditions as published, GBD causes, metrics, the dimensions that must never be
   added across and why, and caveats. Each hit keeps the path that put it there, so the routing explains itself.
5. **Answer (optional, `--answer`):** Claude (`claude-opus-5-5`, low effort, server-side refusal fallback) routes the
   question using only the fact cards, cites dataset ids and is told never to state a count or rate.

   For "Has tuberculosis been going up in the US and worldwide?" it put WHO's TB incidence first (estimates with
   uncertainty bounds, re-estimated each release), NNDSS second (reported US counts since 2022 only; read the
   year-to-date figure from the year's last week rather than summing weeks), and ruled out the Detroit file as
   city and state only, with no numbers stated.

```text
$ uv run python graphrag.py "What datasets cover Staphylococcus aureus?" --top 4
Linked entities: Pathogen:Staphylococcus aureus, Condition:Invasive Staphylococcus aureus, ...
Vector RAG: ['cdc_haicviz_isa', 'cdc_abcs_pneumococcal', 'cdc_beam_report', 'cdc_haicviz_cdi']
GraphRAG:   ['cdc_haicviz_isa', 'cdc_abcs_pneumococcal', 'cdc_nhsn_ar_hai', 'cdc_nndss_weekly']
 1.57  cdc_nhsn_ar_hai
         - graph: reports Methicillin-resistant Staphylococcus aureus (pathogen Staphylococcus aureus)
 1.54  cdc_nndss_weekly
         - graph: reports Vancomycin-resistant Staphylococcus aureus
```

## MCP server

[mcp_server.py](mcp_server.py) exposes three read-only tools. None accepts Cypher from the caller; every query is
fixed and parameterised.

| Tool | What it gives |
|---|---|
| `route_question` | Ranked datasets for a question, each with why and its fact card |
| `related_datasets` | Datasets sharing a condition, pathogen or GBD cause with one dataset: what else to check |
| `governing_decisions` | The ADR passages most relevant to a topic (e.g. "can a model extract numbers from a PDF" returns ADR 0006) |

```bash
claude mcp add hdr-graph -- uv run --project "$PWD" python "$PWD/mcp_server.py"
```

## RDF and OWL

[export_rdf.py](export_rdf.py) writes the same entities and relationships as an OWL ontology
([rdf/ontology.ttl](rdf/ontology.ttl): classes, object and datatype properties with domains and ranges, an
inverse property) and instance data (`rdf/graph.ttl`, about 9,500 triples, generated and not committed), so the
graph loads into a triple store such as Stardog or GraphDB. It then runs a SPARQL query (datasets by the pathogen
behind the condition they report) as a check. The `w3id.org` IRIs are placeholders: nothing is registered there.

## Run it

Needs Python 3.12+, [uv](https://docs.astral.sh/uv/) and Neo4j 5.26 (Community is enough).

```bash
# Neo4j: Docker, or the tarball with Java 17/21
docker run -d -p 7474:7474 -p 7687:7687 -e NEO4J_AUTH=neo4j/graphrag-demo neo4j:5.26-community

cd labs/graphrag
uv sync
uv run python build_graph.py --repo ../.. --wipe   # ~2 min, mostly embedding
uv run python graphrag.py "Lyme disease by county over time"
uv run python eval_retrieval.py                     # writes eval/results.md
uv run python export_rdf.py                         # writes rdf/
uv run --group dev pytest                           # offline: tiny fixture, no Neo4j
```

`NEO4J_URI`, `NEO4J_USER` and `NEO4J_PASSWORD` override the defaults. For `--answer`, run `ant auth login` or set
`ANTHROPIC_API_KEY`. Inside a Claude Code session, `ANTHROPIC_BASE_URL` points at Claude Code's own backend, so set
it to `https://api.anthropic.com` for the run.

## Example queries

```cypher
// Datasets with state-level data on any condition caused by Klebsiella pneumoniae
MATCH (:Pathogen {key: 'klebsiella pneumoniae'})<-[:CAUSED_BY]-(c:Condition)<-[r:REPORTS]-(d:Dataset)
      -[:COVERS_GEOGRAPHY]->(:GeographyLevel {key: 'state'})
RETURN d.key, r.as_published;

// What must never be added across in NHSN AR, and why
MATCH (:Dataset {key: 'cdc_nhsn_ar_hai'})-[:HAS_DIMENSION]->(x:Dimension {non_additive: true})
RETURN x.name, x.non_additive_reason;

// Conditions reported by more than two sources: candidates for cross-checking
MATCH (c:Condition)<-[:REPORTS]-(d:Dataset) WITH c, collect(d.key) AS ds WHERE size(ds) > 2
RETURN c.name, ds ORDER BY size(ds) DESC;

// Quality rules across all contracts, by ODCS dimension and severity
MATCH (:Dataset)-[:GOVERNED_BY]->(:Contract)-[:HAS_RULE]->(q:QualityRule)
RETURN q.dimension, q.severity, count(*) ORDER BY count(*) DESC;
```

## Known limits

- **Abbreviations need reviewed aliases.** "Which sources track MRSA?" ranks BEAM first, because no catalog entry
  says "MRSA" means "Methicillin-resistant Staphylococcus aureus", so entity linking only catches labels like
  "Linezolid-resistant MRSA". The fix belongs in reviewed data (`conditions.aliases`, and `dim_condition_link`
  in epic #337), not in a model's guess. Aliases already load as Condition nodes; an `ALIAS_OF` edge is the next step.
- Vector scores are summed per dataset, which favours datasets with many chunks. I left it as is rather than tune
  it against an eval I wrote myself.
- The `--answer` step has been run by hand on a few questions, not scored: the eval covers retrieval only.
- Conditions are merged only on case and spacing, so publishers' differing labels for one disease stay separate
  nodes (as hard rule 1 requires); linking them is the reviewed `dim_condition_link` work in #337.
