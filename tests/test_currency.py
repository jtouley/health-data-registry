"""How current a copy is (ADR 0022, #775): recorded at load, shown in describe_dataset and get_provenance only.

Synthetic toy rows (tests/conftest.py): Michigan runs through 2024, Ohio and the US rows through 2023.
"""

from __future__ import annotations

import json
from pathlib import Path

from health_data_registry import tools
from health_data_registry.query import Engine
from health_data_registry.registry import Registry
from health_data_registry.store import latest_snapshot


def test_the_manifest_records_the_latest_period_and_the_places_behind_it(lake: Path) -> None:
    found = latest_snapshot(lake, "toy_cases")
    assert found is not None
    doc = json.loads((found[0] / "manifest.json").read_text())
    cur = doc["currency"]
    assert cur["data_through"] == "2024"
    assert cur["lagging_places"] == {"OHIO": "2023", "US RESIDENTS": "2023"}
    assert cur["publisher_through"] is None  # never worked out from the copy


def test_describe_dataset_and_get_provenance_give_the_registry_date_only(
    lake: Path, registry: Registry
) -> None:
    eng = Engine(registry=registry, lake=lake)
    text = tools.describe_dataset(registry, "toy_cases", eng)
    assert isinstance(text, str)
    assert "How current:\n- The registry's copy runs through 2024." in text
    assert "OHIO through 2023" in text
    # The publisher states no latest period here: its page, never a guessed date.
    assert "own latest period isn't recorded here; its page has it" in text
    prov = tools.get_provenance(registry, eng, source_id="toy_cases", fmt="json")
    assert isinstance(prov, dict)
    assert "How current: The registry's copy runs through 2024." in prov["notes"]


def test_a_copy_without_the_key_is_worked_out_on_read(lake: Path, registry: Registry) -> None:
    found = latest_snapshot(lake, "toy_cases")
    assert found is not None
    eng = Engine(registry=registry, lake=lake)
    eng.manifest("toy_cases")
    held = eng.held_manifest("toy_cases")
    assert held is not None
    held.currency.clear()  # as a snapshot made before it was recorded
    cur = eng.currency("toy_cases")
    assert cur is not None and cur["data_through"] == "2024"


def test_a_data_answer_never_volunteers_how_current_it_is(lake: Path, registry: Registry) -> None:
    eng = Engine(registry=registry, lake=lake)
    out = tools.get_series(registry, eng, condition="Legionellosis", locations=["Michigan"])
    assert isinstance(out, str) and "runs through" not in out and "How current" not in out


def test_a_copy_behind_the_publisher_gives_both_dates(registry: Registry) -> None:
    from health_data_registry.store import currency_lines

    ds = registry.get("toy_cases")
    cur = {
        "data_through": "2024",
        "publisher_through": {"value": "2025", "from": "the publisher's data page"},
    }
    assert currency_lines(ds, cur) == [
        "The registry's copy runs through 2024.",
        f"{ds.entry.publisher} has published data through 2025 (as the publisher's data page states).",
    ]
