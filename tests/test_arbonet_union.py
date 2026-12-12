"""fct_arbonet_state_annual reads every ArboNET fact (issue 667): the one place each state's kind is declared.

The union mart's SQL is hand-written, so a new ArboNET source (a seventh fct_cdc_arbonet_<x>) must be added to it,
and to its row-count test, by hand. This finds the ArboNET facts from the model contracts themselves, so nothing about
which diseases exist is written here, and fails until both files read every one of them.
"""

from __future__ import annotations

import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
UNION = ROOT / "transform" / "models" / "marts" / "fct_arbonet_state_annual.sql"
ROW_TEST = ROOT / "transform" / "tests" / "fct_arbonet_state_annual_keeps_every_row_of_each_fact.sql"


def _arbonet_facts() -> set[str]:
    return {
        p.name.removesuffix(".odcs.yaml")
        for p in (ROOT / "contracts" / "models").glob("fct_cdc_arbonet_*.odcs.yaml")
    }


def _refs(path: Path) -> dict[str, str]:
    """Each fact the file reads, with the source_id it names beside that ref. Fails when a fact is read twice, a
    source is named twice, or a ref line doesn't name its source on the same line: a dict would hide any of them."""
    text = path.read_text()
    pairs = re.findall(r"'(cdc_arbonet_[a-z]+)'[^\n]*?ref\('(fct_cdc_arbonet_[a-z]+)'\)", text)
    unpaired = [
        line.strip()
        for line in text.splitlines()
        if "ref('fct_cdc_arbonet_" in line and not re.search(r"'cdc_arbonet_[a-z]+'[^\n]*?ref\(", line)
    ]
    assert not unpaired, f"{path.name}: a ref with no source_id on its line: {unpaired}"
    facts, sources = [f for _, f in pairs], [s for s, _ in pairs]
    assert len(set(facts)) == len(facts), f"{path.name}: a fact is read twice: {facts}"
    assert len(set(sources)) == len(sources), f"{path.name}: a source is named twice: {sources}"
    return {fact: source for source, fact in pairs}


def test_there_are_arbonet_facts_to_read() -> None:
    assert len(_arbonet_facts()) >= 6


def test_the_union_reads_every_arbonet_fact_once_under_its_own_source() -> None:
    refs = _refs(UNION)
    assert set(refs) == _arbonet_facts()
    assert all(source == fact.removeprefix("fct_") for fact, source in refs.items()), refs


def test_the_row_count_test_checks_every_arbonet_fact() -> None:
    refs = _refs(ROW_TEST)
    assert set(refs) == _arbonet_facts()
    assert all(source == fact.removeprefix("fct_") for fact, source in refs.items()), refs


def test_no_arbonet_fact_declares_a_place_level_of_its_own() -> None:
    """The kind of place is declared once, in the union mart, so the copies can't drift apart again."""
    for fact in _arbonet_facts():
        doc = yaml.safe_load((ROOT / "contracts" / "models" / f"{fact}.odcs.yaml").read_text())
        schema = doc["schema"][0]
        assert "place_level" not in {p["name"] for p in schema["properties"]}, fact
        dims = next(c["value"] for c in schema["customProperties"] if c["property"] == "conformedDimensions")
        assert "level" not in dims["place"], fact
    union = yaml.safe_load((ROOT / "contracts" / "models" / "fct_arbonet_state_annual.odcs.yaml").read_text())
    schema = union["schema"][0]
    assert "place_level" in {p["name"] for p in schema["properties"]}
