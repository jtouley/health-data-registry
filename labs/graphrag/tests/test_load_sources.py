"""Offline tests for the loader, the full-text escaping and the eval scorer (no Neo4j, no network)."""

from pathlib import Path

import pytest

from eval_retrieval import score
from load_sources import load_all, norm

FIXTURE = Path(__file__).parent / "fixture"


@pytest.fixture(scope="module")
def graph():
    return load_all(FIXTURE)


def test_dataset_and_its_neighbours(graph):
    assert ("Dataset", "demo_amr") in graph.nodes
    rels = {(e.rel, e.dst_label, e.dst_key) for e in graph.edges if e.src_key == "demo_amr"}
    assert ("PUBLISHED_BY", "Publisher", "CDC") in rels
    assert ("LICENSED_UNDER", "Licence", "public-domain-us-federal") in rels
    assert ("COVERS_GEOGRAPHY", "GeographyLevel", "state") in rels
    assert ("REPORTS", "Condition", "carbapenem-resistant klebsiella") in rels
    assert ("GOVERNED_BY", "Contract", "contracts/demo_amr.odcs.yaml") in rels


def test_condition_keys_fold_case_and_spacing_only(graph):
    assert norm("MDR  Klebsiella") == "mdr klebsiella"
    assert ("Condition", "mdr klebsiella") in graph.nodes
    # The same label from conditions.labels and gbd.causes is one node, reported once.
    reports = [
        e for e in graph.edges if e.rel == "REPORTS" and e.dst_key == "carbapenem-resistant klebsiella"
    ]
    assert len(reports) == 1


def test_aliases_become_conditions_but_never_reported(graph):
    assert ("Condition", "crkp") in graph.nodes and ("Condition", "cr-kleb") in graph.nodes
    assert not [e for e in graph.edges if e.rel == "REPORTS" and e.dst_key in {"crkp", "cr-kleb"}]


def test_gbd_alignment_and_pathogen(graph):
    rels = {(e.src_key, e.rel, e.dst_key) for e in graph.edges}
    assert ("carbapenem-resistant klebsiella", "ALIGNS_TO_GBD_CAUSE", "other infectious diseases") in rels
    assert ("carbapenem-resistant klebsiella", "CAUSED_BY", "klebsiella pneumoniae") in rels


def test_contract_fields_rules_and_semantic_model(graph):
    rels = {(e.src_label, e.rel, e.dst_key) for e in graph.edges}
    assert ("Contract", "DEFINES", "demo_amr.percent_resistant") in rels
    assert ("Contract", "HAS_RULE", "demo_amr:rows_match") in rels
    assert ("Field", "HAS_RULE", "demo_amr:pct_range") in rels
    assert ("Dataset", "HAS_METRIC", "demo_amr.percent_resistant_overall") in rels
    assert ("Metric", "USES_MEASURE", "demo_amr.percent_resistant") in rels
    assert graph.nodes[("Dimension", "demo_amr.phenotype")].props["non_additive"] is True


def test_adrs_and_their_links(graph):
    assert graph.nodes[("ADR", "0006")].props["status"] == "Accepted"
    assert ("ADR", "REFERENCES", "0007") in {(e.src_label, e.rel, e.dst_key) for e in graph.edges}


def test_chunks_are_tied_to_a_node_and_a_source_file(graph):
    kinds = {c.kind for c in graph.chunks}
    assert {"grain", "caveat", "description", "field", "metric", "adr"} <= kinds
    assert all((c.about_label, c.about_key) in graph.nodes for c in graph.chunks)
    assert all((FIXTURE / c.source).exists() for c in graph.chunks)
    assert len({c.id for c in graph.chunks}) == len(graph.chunks)


def test_lucene_terms_escape_and_drop_stopwords():
    from graphrag import _lucene_terms

    assert _lucene_terms("Which sources track C. diff (CDI)?") == r"track OR diff OR CDI"
    assert _lucene_terms("E.coli: carbapenem-resistant") == r"E.coli OR carbapenem\-resistant"


def test_eval_scorer():
    s = score(["a", "x", "b"], {"a", "b", "c"}, k=2)
    assert s == {"recall": pytest.approx(1 / 3), "hit1": 1.0, "mrr": 1.0}
    assert score(["x", "y"], {"a"}, k=5) == {"recall": 0.0, "hit1": 0.0, "mrr": 0.0}
