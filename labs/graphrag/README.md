# GraphRAG over health-data-registry

A Neo4j knowledge graph built from this repo's reviewed metadata (catalog entries, ODCS data contracts, dbt-style
semantic models and ADRs) and from the dbt reference tables (places, declared coverage, reviewed condition names,
mart lineage). It comes with graph-based retrieval (GraphRAG), a query planner, two interchangeable vector stores
(Neo4j's vector index and LanceDB), a retrieval eval against plain vector RAG, an OWL/RDF export and a read-only MCP
server.

It answers the routing question that comes before the numbers: *which public datasets can answer this, and what
must I know before reading them?* The numbers themselves stay with the registry's own MCP tools.

> A lab on a `wip/` branch, not part of the registry: it has its own `pyproject.toml`, touches nothing under
> `src/`, and isn't covered by the repo's CI, review round or go-live gate.

## Results

24 routing questions in clinicians' wording, gold datasets written by hand from the catalog
([eval/questions.yaml](eval/questions.yaml), per-question table in [eval/results.md](eval/results.md)), each
method run on each vector store:

| Vector store | Method | recall@5 | hit@1 | MRR |
|---|---|---|---|---|
| Neo4j (HNSW index) | Vector RAG (chunks only) | 0.84 | 0.88 | 0.91 |
| Neo4j (HNSW index) | GraphRAG (chunks + entity linking + graph expansion) | **0.98** | 0.88 | 0.92 |
| Lance (exact search) | Vector RAG | 0.81 | 0.88 | 0.90 |
| Lance (exact search) | GraphRAG | **0.98** | 0.83 | 0.90 |

The difference is one pattern. NNDSS Weekly reports 138 conditions in one table, so no single passage about it is
very similar to a question about one of them, and vector search misses it for tuberculosis, salmonella, syphilis,
pneumococcal disease and Zika. The graph reaches it in one hop: `(:Condition {name: "Zika virus disease,
non-congenital"})<-[:REPORTS]-(:Dataset)`. The same holds through pathogens: a question about *Staphylococcus
aureus* reaches NHSN's MRSA phenotype via `(:Pathogen)<-[:CAUSED_BY]-(:Condition)<-[:REPORTS]-(:Dataset)`.

GraphRAG was worse on one question (conference abstracts: 0.50 vs 0.75), where graph boosts for other datasets
pushed two abstract registries out of the top 5.

The graph's gain doesn't depend on the store: GraphRAG reaches the same recall on both. The vector baseline does,
a little. Both stores hold the same 888 vectors (checked: cosine 1.0 for every chunk), and the same query scores
within 0.003 on either, yet the top 12 chunks come back in the same order for only 4 of 24 questions and share
267 of 288 chunks. Neo4j's index is approximate (HNSW, with quantization on by default since 5.23) and Lance, with
no index built, searches exactly; many chunks score within a hair of each other, so which ones make the top 12
moves, and summing chunk scores per dataset (see Known limits) amplifies it. On one question (a social
vulnerability measure for county rates) that swaps the first two datasets.

The reference layer (below) changed one ranking in the eval: "Whooping cough reports this season" now reaches NNDSS
second rather than third, through the reviewed other name for Pertussis. For "Which sources track MRSA?" NHSN was
already in the top 5 through labels like "Linezolid-resistant MRSA"; it now arrives second, through the reviewed
abbreviation, with that as its stated reason.

### On the held-out set

My own 24 questions above were written by the person who built the retrieval. The held-out set wasn't:
60 questions written by a fresh agent that read only `catalog/`, every gold set checked by a second one, sealed by
sha256 ([eval/heldout/](eval/heldout/README.md)). I've seen only counts and the hash; [eval_heldout.py](eval_heldout.py)
scores it and shows nothing but aggregates and opaque question ids.

| Run | Store | Method | recall@5 | hit@1 | MRR |
|---|---|---|---|---|---|
| Baseline acdd8e1 | Neo4j | Vector RAG | 0.919 | 0.767 | 0.847 |
| Baseline acdd8e1 | Neo4j | GraphRAG | 0.944 | 0.767 | 0.861 |
| This branch (reference layer) | Neo4j | Vector RAG | 0.919 | 0.767 | 0.847 |
| This branch (reference layer) | Neo4j | GraphRAG | 0.944 | 0.767 | 0.861 |
| This branch (reference layer) | Lance | Vector RAG | 0.919 | 0.767 | 0.844 |
| This branch (reference layer) | Lance | GraphRAG | 0.961 | 0.767 | 0.862 |

Two things follow:
- **My own set overstated the graph.** There GraphRAG beat vector RAG by 0.14 recall@5 (0.98 vs 0.84); here by
  0.025 (0.944 vs 0.919), with the same hit@1. The gain is real but small, and my questions leaned towards the
  multi-condition tables the graph is good at.
- **Nothing on this branch is above the baseline on the held-out set.** The reference layer changes no held-out
  question on Neo4j. Lance with the graph gains on 3 metrics and loses on 1, so it fails the gate too.

### Against what the registry ships today

The adoption question isn't graph against my own vector baseline; it's graph against the routing tools already
in main (74b7486), scored on the same sealed questions by [eval_shipped.py](eval_shipped.py):

| Method | Held-out recall@5 | hit@1 | MRR | Visible recall@5 | hit@1 | MRR |
|---|---|---|---|---|---|---|
| `search_datasets` (shipped; keyword match over catalog text and reviewed aliases) | **0.958** | **0.833** | **0.904** | 0.944 | 0.833 | 0.899 |
| `suggest_datasets` (shipped; declared coverage) | **0.964** | 0.783 | 0.876 | 0.854 | 0.792 | 0.826 |
| Vector RAG (this lab, Neo4j) | 0.919 | 0.767 | 0.847 | 0.84 | 0.88 | 0.91 |
| GraphRAG (this lab, Neo4j) | 0.944 | 0.767 | 0.861 | 0.98 | 0.88 | 0.92 |

Per held-out question, GraphRAG against `search_datasets`: recall better on 3 and worse on 3, hit@1 better on 5
and worse on 9, MRR better on 6 and worse on 13. On questions I didn't write, the shipped keyword search puts the
right dataset first more often than the graph does, with no server, no embeddings and no weights. The graph's lead
on my own set came from my questions.

One caution: the held-out questions were written from `catalog/`, the same text `search_datasets` matches, and
the writer may have kept its vocabulary despite paraphrasing. That favours keyword search somewhat; it doesn't
explain a gap of 0.07 hit@1. `search_datasets` was given the whole question as its topic, which is not its
intended use, and it still came first.

### Verified against the baseline

Nothing here goes to main unless it is verified above the current baseline. The baseline is the run of commit
acdd8e1 (metadata graph, Neo4j store), frozen per question in [eval/baseline.json](eval/baseline.json).
[verify_baseline.py](verify_baseline.py) passes a run only if no question gets worse on recall@5, hit@1 or MRR
and at least one gets better. A higher mean with one question worse fails.

| Change | vs baseline | Verdict |
|---|---|---|
| Code refactor (store interface), same graph | identical on all 24 questions | no change |
| Reference layer, Neo4j, GraphRAG | 1 gain (whooping cough, MRR 0.33 to 0.50), 0 regressions | **above baseline** |
| Lance, vector only | 0 gains, 3 regressions (hepatitis C by state, conference abstracts, whooping cough) | not above baseline |
| Lance, GraphRAG | 1 gain, 2 regressions (social vulnerability question: hit@1 and MRR) | not above baseline |

That table is on my own 24 questions. The held-out set is the gate that counts, because I can't have tuned to it:

| Change | Held-out vs baseline (60 questions) | Verdict |
|---|---|---|
| Reference layer, Neo4j, GraphRAG | 0 gains, 0 regressions | not above baseline |
| Lance, vector only | 1 gain, 2 regressions | not above baseline |
| Lance, GraphRAG | 3 gains, 1 regression | not above baseline |

So nothing on this branch is a candidate for main yet. The reference layer's one gain on my own set doesn't hold
up on questions I didn't write, and Lance moves rankings both ways. It also depends on two unmerged branches.

**Read these numbers with care.** I wrote both the questions and the retrieval, the gold sets come from the same
catalog the graph is built from, and there is no held-out set. It shows the mechanism, not a general result.

## What's in the graph

2,677 nodes (888 of them text chunks) and 3,126 relationships, all parsed deterministically from files a
maintainer reviews or tables dbt builds from them. No model writes to the graph (hard rule 9, [ADR 0006](../../docs/adr/0006-no-llm-extraction.md)); the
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
  AL[Alias] -->|NAME_FOR| C
  C -->|RELATED_NOT_SAME| C
  D -->|DECLARES_COVERAGE / COVERAGE| PL[Place] -->|PART_OF| PL
  MA[Mart] -->|BUILT_FROM| D
```

| Source | Becomes |
|---|---|
| `catalog/*.yaml` | Dataset, Publisher, Licence, Portal, GeographyLevel, research and ID areas; Condition from `conditions.labels` and `gbd.causes`, with GBDCause and Pathogen; grain and caveat chunks |
| `contracts/*.odcs.yaml` | Contract, Field (451 columns), QualityRule (243, with ODCS dimension and severity); description and column chunks |
| `semantic/*.yaml` | Dimension (with `non_additive` and the reason), Measure, Metric; metric chunks |
| `docs/adr/*.md` | ADR with status and the ADRs it links to; one chunk per section |
| dbt reference tables ([load_marts.py](load_marts.py)) | Place, Alias, Mart; coverage, name and lineage edges (next section) |

888 text chunks are embedded locally (`BAAI/bge-small-en-v1.5`, ONNX, no API key) into a Neo4j vector index;
condition, pathogen, cause, dataset and publisher names go into a full-text index for entity linking.

## The reference layer: the graph plans, DuckDB executes

[load_marts.py](load_marts.py) loads the outputs of `make transform` (the repo's dbt build, run on its synthetic
fixtures) rather than defining anything again. Fact rows stay in DuckDB with their provenance; the graph holds only
what routing and planning need.

| dbt model | Becomes |
|---|---|
| `dim_place` | 326 Place nodes (nation, states, counties, WHO regions, countries) with `PART_OF` and `TERRITORY_OF` |
| `dim_dataset_coverage` | `(:Dataset)-[:DECLARES_COVERAGE]->(:Place)`: what a contract declares it covers, with the basis URL and quote; current declarations only |
| `fct_dataset_place_year_coverage` | `(:Dataset)-[:COVERAGE]->(:Place)` with the years under each status (`covered_years`, ...) |
| `dim_condition` | 32 Alias nodes: reviewed abbreviations, organism names and other names, `NAME_FOR` the publisher's label, only for the datasets that declare them (MRSA for NHSN, whooping cough for NNDSS) |
| `dim_condition_link` | `(:Condition)-[:RELATED_NOT_SAME]->(:Condition)`: labels a publisher changed with a new case definition, which must not be added together |
| `target/manifest.json` | 24 Mart nodes with grain, columns and their place and time columns, `BUILT_FROM` the raw datasets they read (walked through the dbt lineage), `JOINS` the marts they use |

`dim_condition_link` is not a synonym table: its every row is `related_not_same` (NNDSS's acute hepatitis B before
and after the 2024 case definition, for example), so it becomes an edge that keeps the labels apart, not an
`ALIAS_OF` that would merge them. The names that do mean the same thing are `dim_condition`'s, and they link only
when the whole name is in the question: "measles" alone does not link "German measles" (Rubella).

The planner (`graphrag.py --plan`, MCP tool `plan_query`) takes the places and years a question names and, for
each top dataset, reports what its contract declares it covers (directly or through a parent place), which of
those years have rows, and which mart to read with which columns:

```text
$ uv run python graphrag.py "Measles cases in Michigan counties in 2025 and 2026" --top 3 --plan
GraphRAG:   ['mdhhs_measles_county', 'cdc_nndss_weekly']
mdhhs_measles_county  Michigan: declared full (83 county rows, no total row); 2025: no row, 2026: covered
cdc_nndss_weekly      Michigan via United States: declared full; 2025, 2026: covered;
                      read marts.fct_cdc_nndss_weekly (place_key, jurisdiction; mmwr_year, mmwr_week)
                      or marts.fct_cdc_nndss_annual (place_key; mmwr_year)
```

(Abridged from the JSON.) A place with no declaration is reported as `declared: false`, which is not the same as not
covered: WHO's TB incidence declares nothing for Texas because it reports countries.

These tables come from two branches not yet in main (`fix/places-dim-v2` at a14f367 and `fix/condition-synonyms`
at 9ec84c9), built on CI's synthetic fixtures, so the coverage years are the fixtures' years, not the publishers'.
The place, alias and link rows come from reviewed declarations and are the real ones.

## Two vector stores: Neo4j and Lance

[vector_store.py](vector_store.py) puts both behind one `search(vector, k)` that returns the same rows on the same
score scale, so the retrieval code doesn't know which it reads (`--store neo4j|lance`, `HDR_VECTOR_STORE` for the
MCP server, `--stores` for the eval).

| | Neo4j vector index | LanceDB |
|---|---|---|
| Runs as | a server (Java), alongside the graph | a library: files in `lance/` |
| Search here | approximate (HNSW, quantized) | exact (no index at this size; IVF-PQ when it grows) |
| Versions | none: a rebuild overwrites | every write is a new table version, so a run can name what it searched |
| Also does | graph traversal in the same query (`governing_decisions` joins chunk to ADR in one Cypher) | full-text and SQL-style filters beside the vector, and reads straight into DuckDB through Arrow |

For this demo Neo4j stays the graph and Lance is an alternative for the chunk vectors. In the registry itself,
which has no graph server, the better fit is DuckDB plus Lance: the planned `find_prior_work` index of conference
abstracts would be a versioned Lance table, pinned in the build manifest like any other input.

## How retrieval works

[graphrag.py](graphrag.py):

1. **Vector search** over the chunks in either store (this alone is the baseline).
2. **Entity linking:** Lucene full-text match of the question against Condition, Pathogen, GBDCause, Dataset,
   Publisher and Alias names (an alias only when its whole name is in the question).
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

[mcp_server.py](mcp_server.py) exposes four read-only tools. None accepts Cypher from the caller; every query is
fixed and parameterised.

| Tool | What it gives |
|---|---|
| `route_question` | Ranked datasets for a question, each with why and its fact card |
| `plan_query` | For the places and years a question names: declared coverage, years with rows, and which mart and columns to read |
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
uv run python vector_store.py --repo ../..          # the Lance table, ~2 min, same embeddings

# The reference layer: build the dims with dbt on a branch that has them (from the repo root, in a worktree)
git worktree add ../places origin/fix/places-dim-v2 && (cd ../places && make transform)
git worktree add ../conds origin/fix/condition-synonyms && (cd ../conds && make transform)
uv run python load_marts.py --places-db ../../../places/transform/target/ci.duckdb \
  --conditions-db ../../../conds/transform/target/ci.duckdb \
  --manifest ../../../places/transform/target/manifest.json

uv run python graphrag.py "Lyme disease by county over time" [--store lance] [--plan]
uv run python eval_retrieval.py                     # both stores; writes eval/results.md and eval/run.json
uv run python verify_baseline.py [--store lance]    # exit 1 unless above the baseline
uv run python eval_heldout.py --stores neo4j,lance --out eval/heldout_run.json   # the sealed set; aggregates only
uv run python verify_baseline.py --baseline eval/heldout_baseline.json --run eval/heldout_run.json [--store lance]
uv run python export_rdf.py                         # writes rdf/
uv run --group dev pytest                           # offline: tiny fixture, no Neo4j
```

`make transform` runs `dbt deps` once; where GitHub's tarball host is blocked, clone the two packages at their
pinned tags into `transform/dbt_packages/` instead, and `scripts/dbt_packages.py` checks them against the reviewed
sha256 digests either way. `NEO4J_URI`, `NEO4J_USER` and `NEO4J_PASSWORD` override the defaults. For `--answer`, run `ant auth login` or set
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

- **"Which sources track MRSA?" still ranks BEAM first.** The reviewed abbreviation now links MRSA to NHSN, which
  comes second; BEAM is first on summed text similarity alone (next point).
- Vector scores are summed per dataset, which favours datasets with many chunks, and makes the ranking sensitive
  to which near-tied chunks make the top 12 (the Neo4j/Lance difference above). I left it as is rather than tune
  it against an eval I wrote myself.
- The reference layer reads dbt outputs from two unmerged branches built on synthetic fixtures; one county a
  coverage declaration names (`US-26163`) isn't in the fixture's `dim_place`, so it loads as a bare Place. Ranking
  doesn't use coverage yet: the planner reports it, and an undeclared place is not evidence of no data.
- The RDF export covers the metadata graph, not yet the reference layer.
- The `--answer` step has been run by hand on a few questions, not scored: the eval covers retrieval only.
- Conditions are merged only on case and spacing, so publishers' differing labels for one disease stay separate
  nodes (as hard rule 1 requires). Reviewed names link to them through Alias; nothing merges them.
