"""Open questions reach every numeric answer (#289, hard rule 2 / ADR 0018: qualify, don't decide).

A contract's openQuestions are what isn't yet confirmed with the publisher about how its figures read. Until #289
they reached only describe_dataset and list_caveats, so a number tool could hand a physician a figure whose meaning
an open question leaves open, with nothing saying so. Every tool that returns figures from a source with open
questions now says, in plain words, how many there are and where each is set out. The questions are written for the
maintainer in the contract's own terms (field names, tool names), so an answer never quotes them (hard rule 12).
"""

from __future__ import annotations

import dataclasses
import re
from pathlib import Path
from typing import Any

import pytest

from health_data_registry import analysis, published, tools
from health_data_registry.query import Engine
from health_data_registry.registry import Registry, load_registry, unconfirmed_notes
from health_data_registry.store import build_snapshot, write_ndjson
from tests.conftest import raw_fetch
from tests.source_cdc_haicviz_mugsi_helpers import _row as mugsi_row

ROOT = Path(__file__).resolve().parents[1]
TOY_QUESTION = "Is 'N' a true zero or not notifiable?"  # tests/conftest.py's toy contract
ONE = "One question about how this source's figures read is not yet confirmed with the publisher"


def _notes(out: Any) -> list[str]:
    assert isinstance(out, dict), out
    return list(out.get("notes") or [])


def _carries(notes: list[str], dataset: str) -> bool:
    # A one-source answer may print its notes bare; one that joins sources names each note's source.
    return any(n.startswith((ONE, f"{dataset}: {ONE}")) for n in notes)


def test_the_note_counts_the_questions_in_plain_words_and_never_quotes_them(
    registry: Registry,
    lake: Path,
) -> None:
    reg = registry
    ds = reg.get("toy_cases")
    [note] = unconfirmed_notes(ds)
    assert note.startswith(ONE) and "What to do next: describe_dataset sets out each one." in note
    assert TOY_QUESTION not in note
    many = _with_questions(ds, *(["a?"] * 12))
    assert unconfirmed_notes(many)[0].startswith(
        "12 questions about how this source's figures read are not yet"
    )
    none = _with_questions(ds)
    assert unconfirmed_notes(none) == []


def test_no_real_source_puts_a_field_name_beside_its_figures() -> None:
    """The real contracts' questions name fields (caseDefinitions, totalRows) and tools; the note never does."""
    for ds in load_registry(ROOT):
        for note in unconfirmed_notes(ds):
            assert not re.search(r"\b[a-z]+[A-Z]\w*\b", note), (ds.id, note)
            assert not any(q in note for q in ds.contract.open_questions), ds.id


def test_get_series_and_aligned_carry_the_note(registry: Registry, lake: Path) -> None:
    reg, eng = registry, Engine(registry=registry, lake=lake)
    for out in (
        tools.get_series(reg, eng, condition="legionellosis", locations=["Michigan"], fmt="json"),
        tools.get_aligned_with_gbd(reg, eng, condition="legionellosis", locations=["Michigan"], fmt="json"),
    ):
        assert _carries(_notes(out), "toy_cases"), _notes(out)


def test_query_sql_carries_the_note(registry: Registry, lake: Path) -> None:
    eng = Engine(registry=registry, lake=lake)
    out = tools.query_sql(eng, sql="SELECT * FROM toy_cases LIMIT 3", fmt="json")
    assert _carries(_notes(out), "toy_cases"), _notes(out)


def test_published_figure_answers_carry_every_general_caveat_not_the_first_three(
    registry: Registry,
    lake: Path,
) -> None:
    reg, eng = registry, Engine(registry=registry, lake=lake)
    ds = reg.get("toy_cases")
    many = [f"Toy caveat {i}." for i in range(6)]
    wide = dataclasses.replace(ds, entry=ds.entry.model_copy(update={"caveats": many}))
    notes = published._source_notes(eng, [wide])
    assert [n for n in notes if n.startswith("toy_cases: Toy caveat")] == [f"toy_cases: {c}" for c in many]
    assert _carries(notes, "toy_cases"), notes


# ------------------------------------------------------------------- #1063: a physician's wording, and what it affects

PLAIN = "whether 'N' means no cases or not reportable in that state"


def _with_questions(ds: Any, *items: Any) -> Any:
    from health_data_registry.registry import _open_questions

    return dataclasses.replace(ds, contract=dataclasses.replace(ds.contract, open_question_items=_open_questions(
        list(items), ds.id)))  # fmt: skip


def test_a_question_with_a_physicians_wording_is_quoted_and_the_rest_counted(
    registry: Registry,
    lake: Path,
) -> None:
    reg = registry
    ds = _with_questions(
        reg.get("toy_cases"), {"question": TOY_QUESTION, "plain": PLAIN}, "Is totalRows right?"
    )
    assert unconfirmed_notes(ds) == [
        f"Not yet confirmed with the publisher: {PLAIN}",
        "One other question about how this source's figures read is not yet confirmed with the publisher, so a "
        "figure may not mean what it seems to. What to do next: describe_dataset sets out each one.",
    ]


def test_a_question_that_names_its_conditions_travels_only_with_them(registry: Registry, lake: Path) -> None:
    reg = registry
    ds = _with_questions(
        reg.get("toy_cases"),
        {"question": TOY_QUESTION, "plain": PLAIN, "affects": {"conditions": ["Syphilis"]}},
    )
    assert unconfirmed_notes(ds, ["Syphilis"]) == [f"Not yet confirmed with the publisher: {PLAIN}"]
    assert unconfirmed_notes(ds, ["Legionellosis"]) == []
    assert unconfirmed_notes(ds) == unconfirmed_notes(ds, ["Syphilis"])  # no conditions named: every question


@pytest.mark.parametrize(
    ("item", "why"),
    [
        ({"question": "q?", "plain": "whether caseDefinitions holds"}, "names no field or tool"),
        ({"question": "q?", "plain": "see get_series"}, "names no field or tool"),
        ({"question": "q?", "affects": {"conditions": []}}, "non-empty list"),
        ({"question": "q?", "affects": {"years": [2020]}}, "non-empty list"),
        ({"question": "q?", "why": "x"}, "any of about, plain and affects"),
        ({"plain": "no question"}, "any of about, plain and affects"),
    ],
)
def test_a_malformed_item_is_refused_when_the_contract_loads(item: dict[str, Any], why: str) -> None:
    from health_data_registry.registry import RegistryError, _open_questions

    with pytest.raises(RegistryError, match=why):
        _open_questions([item], "toy")


def test_validate_refuses_an_affected_condition_no_series_answers(tmp_path: Path) -> None:
    from health_data_registry.registry import RegistryError
    from tests.conftest import CONTRACT, write_registry

    old = "{property: openQuestions, value: [\"Is 'N' a true zero or not notifiable?\"]}"
    assert old in CONTRACT
    bad = CONTRACT.replace(
        old, '{property: openQuestions, value: [{question: "q?", affects: {conditions: [Mumps]}}]}'
    )
    with pytest.raises(RegistryError, match="affects names 'Mumps'"):
        load_registry(write_registry(tmp_path / "reg", contract=bad))


@pytest.mark.parametrize(
    ("source", "condition", "words"),
    [
        ("cdc_haicviz_mugsi", "CRE", "don't report it as a rise in CRE"),
        ("cdc_lyme_county_1992_2007", "Lyme disease", "one row with no usable county"),
        ("cdc_lyme_county_1992_2007", "Lyme disease", "how cases were counted"),
    ],
)
def test_the_open_question_that_changes_a_number_is_quoted(source: str, condition: str, words: str) -> None:
    ds = load_registry(Path(__file__).resolve().parents[1]).get(source)
    assert any(words in n for n in unconfirmed_notes(ds, [condition]))


def test_a_trend_with_two_points_gives_the_reason_the_question_and_a_next_step(tmp_path: Path) -> None:
    reg = load_registry(Path(__file__).resolve().parents[1])
    cells = [
        ("2015", "CRE", "Case Rates", "2.96"),
        ("2016", "CRE", "Case Rates", "7.92"),
        ("2016", "CRAB", "Case Rates", "1.1"),
        ("2016", "CRE", "Death Rates", "0.4"),
        ("2016", "CRAB", "Death Rates", "0.3"),
    ]
    rows = [mugsi_row(y, o, t, "All cases", "All cases", v) for y, o, t, v in cells]
    lake = tmp_path / "lake"
    lake.mkdir()
    f = tmp_path / "p.ndjson"
    write_ndjson(f, rows)
    build_snapshot(
        lake,
        reg.get("cdc_haicviz_mugsi"),
        [raw_fetch("https://data.cdc.gov/resource/v4tm-h8pe.json", rows)],
        [f],
    )
    out = analysis.get_trend(
        reg, Engine(registry=reg, lake=lake), condition="CRE", location="United States",
        year_start=2015, year_end=2016, source_id="cdc_haicviz_mugsi", fmt="json",
    )  # fmt: skip
    i = out["columns"].index("change_is")
    assert "at least three points. What to do next:" in " ".join(str(r[i]) for r in out["rows"])
    assert any("don't report it as a rise in CRE" in n for n in out["notes"])
