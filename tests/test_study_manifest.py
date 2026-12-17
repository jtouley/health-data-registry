"""The study manifest (#905, first slice): a small versioned schema, its canonical serialization, and a synthetic
round trip. Synthetic data only (hard rule 5): one hand-written toy study, no lake, no real figures.

A manifest is composed in the client's workspace, never stored by the server (the MCP stays read-only). It records
the protocol, the ordered steps (allowlisted tools and arguments only: never query_sql, a paging pin or a page
number), every input's identity and replay status, and the complete result in a stable, typed order with its hash.
"""

from __future__ import annotations

import asyncio
import copy
import os
from pathlib import Path
from typing import Any
from unittest import mock

import pytest

from health_data_registry import study_manifest as sm
from health_data_registry.registry import load_registry

ROOT = Path(__file__).resolve().parents[1]

COLUMNS = [
    {"name": "place", "type": "text"},
    {"name": "year", "type": "integer"},
    {"name": "cases", "type": "integer", "nullable": True},
    {"name": "rate_per_100k", "type": "number", "scale": 2, "nullable": True},
]
ROWS = [
    ["Michigan", 2022, 12, "0.12"],
    ["Michigan", 2023, 30, "0.30"],
    ["Ohio", 2022, None, None],  # the publisher's "-": no figure, never a zero
    ["Ohio", 2023, 7, "0.06"],
    ["Michigan", 2024, 41, "0.41"],
]


def _inputs() -> list[dict[str, Any]]:
    return [
        {
            "source_id": "toy_cases",
            "publisher": "Centers for Disease Control and Prevention",
            "retrieved_at": "2026-12-01T00:00:00Z",
            "snapshot_id": "toy_cases-20261201-abc123",
            "release_ref": "release-2026-12-01",
            "release_commit": None,
            "raw_sha256": ["a" * 64],
            "contract_version": "0.1.0",
            "semantic_version": "0.1.0",
            "app_revision": "0" * 40,
            "dependency_ref": "uv.lock:" + "b" * 64,
            "replay": "exact_replay",
            "redistribution": True,
            "licence": "public-domain-us-federal",
        }
    ]


def _doc(rows: list[list[Any]] | None = None) -> dict[str, Any]:
    result = sm.assemble_result(
        columns=COLUMNS, row_keys=["place", "year"], pages=[rows if rows is not None else ROWS], row_count=5
    )
    return {
        "schema": sm.SCHEMA,
        "schema_version": sm.SCHEMA_VERSION,
        "protocol": {
            "title": "Clinical C. auris cases by state and year (synthetic)",
            "version": "1",
            "population": "Reported clinical cases, all ages",
            "inclusion": ["States: Michigan, Ohio", "Years: 2022 to 2024"],
        },
        "steps": [
            {
                "tool": "get_series",
                "arguments": {
                    "condition": "Candida auris, clinical",
                    "locations": ["Michigan", "Ohio"],
                    "year_start": 2022,
                    "year_end": 2024,
                },
            }
        ],
        "inputs": _inputs(),
        "result": result,
    }


def test_a_manifest_round_trips_to_identical_canonical_bytes() -> None:
    m = sm.load(_doc())
    once = sm.dumps(m)
    assert sm.dumps(sm.loads(once)) == once
    assert sm.loads(once) == m
    assert sm.digest(m).startswith("sha256:") and len(sm.digest(m)) == 7 + 64


@pytest.mark.parametrize("size", [1, 2, 3, 5])
def test_the_result_is_the_same_whatever_the_page_size(size: int) -> None:
    pages = [ROWS[i : i + size] for i in range(0, len(ROWS), size)]
    paged = sm.assemble_result(columns=COLUMNS, row_keys=["place", "year"], pages=pages, row_count=5)
    whole = sm.assemble_result(columns=COLUMNS, row_keys=["place", "year"], pages=[ROWS], row_count=5)
    assert sm.canonical(paged) == sm.canonical(whole)
    assert paged["output_sha256"] == whole["output_sha256"]


def test_reordered_pages_give_the_same_result_in_key_order() -> None:
    pages = [ROWS[3:], ROWS[:3]]
    got = sm.assemble_result(columns=COLUMNS, row_keys=["place", "year"], pages=pages, row_count=5)
    assert [r[:2] for r in got["rows"]] == [
        ["Michigan", 2022], ["Michigan", 2023], ["Michigan", 2024], ["Ohio", 2022], ["Ohio", 2023],
    ]  # fmt: skip


def test_a_missing_page_is_refused_never_a_shorter_result() -> None:
    with pytest.raises(sm.StudyManifestError, match="4 rows, but the answer has 5"):
        sm.assemble_result(columns=COLUMNS, row_keys=["place", "year"], pages=[ROWS[:4]], row_count=5)


def test_a_duplicated_page_is_refused() -> None:
    with pytest.raises(sm.StudyManifestError, match="twice"):
        sm.assemble_result(columns=COLUMNS, row_keys=["place", "year"], pages=[ROWS, ROWS[:1]], row_count=5)


def test_a_null_stays_null_and_numbers_keep_their_declared_precision() -> None:
    m = sm.load(_doc())
    ohio_2022 = next(r for r in m["result"]["rows"] if r[:2] == ["Ohio", 2022])
    assert ohio_2022[2:] == [None, None]
    with pytest.raises(sm.StudyManifestError, match="rate_per_100k"):
        sm.load(_doc([*ROWS[:4], ["Michigan", 2024, 41, 0.41]]))  # a float, not an exact decimal
    with pytest.raises(sm.StudyManifestError, match="rate_per_100k"):
        sm.load(_doc([*ROWS[:4], ["Michigan", 2024, 41, "0.4"]]))  # not the declared 2 places


def test_a_changed_cell_changes_the_output_hash() -> None:
    a = sm.load(_doc())
    b = sm.load(_doc([*ROWS[:4], ["Michigan", 2024, 42, "0.41"]]))
    assert a["result"]["output_sha256"] != b["result"]["output_sha256"]
    tampered = copy.deepcopy(_doc())
    tampered["result"]["rows"][0][2] = 13
    with pytest.raises(sm.StudyManifestError, match="output hash"):
        sm.load(tampered)


def test_unknown_fields_and_a_newer_major_version_are_refused() -> None:
    extra = _doc()
    extra["notes_to_self"] = "free text"
    with pytest.raises(sm.StudyManifestError, match="notes_to_self"):
        sm.load(extra)
    newer = _doc()
    newer["schema_version"] = "99.0.0"
    with pytest.raises(sm.StudyManifestError, match="newer"):
        sm.load(newer)


@pytest.mark.parametrize(
    ("step", "words"),
    [
        ({"tool": "query_sql", "arguments": {"sql": "SELECT 1"}}, "query_sql"),
        ({"tool": "get_series", "arguments": {"condition": "x", "pin": "abc"}}, "pin"),
        ({"tool": "get_series", "arguments": {"condition": "x", "page": 2}}, "page"),
        ({"tool": "get_series", "arguments": {"condition": {"nested": "x"}}}, "condition"),
    ],
)
def test_steps_hold_only_allowlisted_tools_and_arguments(step: dict[str, Any], words: str) -> None:
    doc = _doc()
    doc["steps"] = [step]
    with pytest.raises(sm.StudyManifestError, match=words):
        sm.load(doc)


def test_steps_are_checked_against_the_tools_the_server_registers() -> None:
    from health_data_registry.query import Engine
    from health_data_registry.server import build_server

    with mock.patch.dict(os.environ, {"HDR_HUB": "off"}):
        reg = load_registry()
        listed = asyncio.run(
            build_server(reg, Engine(registry=reg, lake=Path("lake"), hub=None)).list_tools()
        )
    registered = {t.name: set(t.input_schema["properties"]) for t in listed}
    m = sm.load(_doc())
    assert sm.step_problems(m, registered) == []
    bad = _doc()
    bad["steps"][0]["arguments"]["county"] = "Wayne"
    assert sm.step_problems(sm.load(bad), registered) == ["get_series has no argument 'county'"]


def test_a_restricted_input_is_never_exact_replay_and_its_rows_stay_out() -> None:
    doc = _doc()
    who = load_registry(ROOT).get("who_gho_tb_incidence").entry.licence.id  # the catalog's own id
    doc["inputs"][0].update(redistribution=False, licence=who, replay="exact_replay")
    with pytest.raises(sm.StudyManifestError, match="replayed exactly: set replay to re_query_required"):
        sm.load(doc)
    doc["inputs"][0]["replay"] = "re_query_required"
    with pytest.raises(sm.StudyManifestError, match="rows"):
        sm.load(doc)  # rows from a source whose terms forbid redistribution never go into the artifact
    doc["result"]["rows"] = None
    m = sm.load(doc)
    assert m["result"]["row_count"] == 5 and m["result"]["rows"] is None


# Fix round (#957): each test below reproduces a posted finding.


def test_a_retrieved_at_written_the_way_the_store_writes_it_is_accepted() -> None:
    """The store writes retrieved_at with isoformat(): an offset ("+00:00") and sometimes microseconds."""
    from datetime import UTC, datetime

    for when in (datetime(2026, 12, 1, tzinfo=UTC), datetime(2026, 12, 1, 0, 0, 0, 123456, tzinfo=UTC)):
        doc = _doc()
        doc["inputs"][0]["retrieved_at"] = when.isoformat()
        assert sm.load(doc)["inputs"][0]["retrieved_at"] == when.isoformat()
    doc = _doc()
    doc["inputs"][0]["retrieved_at"] = "1 Dec 2026"
    with pytest.raises(sm.StudyManifestError, match="as get_provenance gives it"):
        sm.load(doc)


def test_rows_left_out_are_refused_when_every_input_may_be_shared() -> None:
    doc = _doc()
    doc["result"]["rows"] = None
    with pytest.raises(sm.StudyManifestError, match="put them back"):
        sm.load(doc)


@pytest.mark.parametrize(
    ("bad", "words"),
    [
        (["Ohio", None, 7, "0.06"], "year has no value"),  # a null key
        (["Ohio", "2023", 7, "0.06"], "year must be an integer"),  # a key of another type
        ([["Ohio"], 2023, 7, "0.06"], "place must be a text"),  # a list where a key goes
    ],
)
def test_assemble_result_refuses_bad_cells_in_plain_words_never_a_type_error(
    bad: list[Any], words: str
) -> None:
    with pytest.raises(sm.StudyManifestError, match=words):
        sm.assemble_result(columns=COLUMNS, row_keys=["place", "year"], pages=[[*ROWS[:4], bad]], row_count=5)


def test_every_refusal_about_pages_and_fields_says_what_to_do() -> None:
    with pytest.raises(sm.StudyManifestError, match="Read the answer's pages again, each once"):
        sm.assemble_result(columns=COLUMNS, row_keys=["place", "year"], pages=[ROWS, ROWS[:1]], row_count=5)
    with pytest.raises(sm.StudyManifestError, match="Read every page of the answer again"):
        sm.assemble_result(columns=COLUMNS, row_keys=["place", "year"], pages=[ROWS[:4]], row_count=5)
    extra = _doc()
    extra["notes_to_self"] = "x"
    with pytest.raises(sm.StudyManifestError, match="newer version of the server, or remove the field"):
        sm.load(extra)
