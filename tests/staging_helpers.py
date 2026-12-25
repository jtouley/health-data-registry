"""A one-table toy contract for the staging tests."""

from __future__ import annotations

from typing import Any

from health_data_registry.registry import parse_contract


def toy_contract(props: list[dict[str, Any]]) -> Any:
    table = {
        "name": "toy",
        "customProperties": [{"property": "totalRows", "value": "none"}],
        "properties": props,
    }
    unreliable = {"property": "unreliableRule", "value": {"kind": "none", "description": "None."}}
    doc = {"apiVersion": "v3.2.0", "kind": "DataContract", "id": "toy", "version": "0.1.0"}
    return parse_contract({**doc, "schema": [table], "customProperties": [unreliable]}, expected_id="toy")
