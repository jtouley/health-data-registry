"""Shared by tests/test_study_manifest.py and the tests that import from it (moved out of that test module as-is)."""

from __future__ import annotations

from typing import Any

from health_data_registry import study_manifest as sm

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
