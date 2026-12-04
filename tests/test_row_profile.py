"""What a loaded copy holds, counted (Engine.row_profile), and query_sql naming the real columns on a bad one."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from health_data_registry import tools
from health_data_registry.query import Engine
from health_data_registry.registry import Registry


def _json(out: Any) -> dict[str, Any]:
    assert isinstance(out, dict), out
    return out


def test_the_profile_counts_rows_and_gives_first_and_last_periods(registry: Registry, lake: Path) -> None:
    eng = Engine(registry=registry, lake=lake)
    assert eng.row_profile("toy_cases") == {
        "total_rows": 6,
        "rows_by_flag": {},
        "periods": {"year": {"first": 2022, "last": 2024, "count": 3}},
    }
    # Nothing loaded: no profile, and nothing is downloaded to make one.
    assert Engine(registry=registry, lake=lake.parent / "empty").row_profile("toy_cases") is None


def test_describe_gives_a_date_dimension_as_first_last_and_count(registry: Registry, lake: Path) -> None:
    eng = Engine(registry=registry, lake=lake)
    info = _json(tools.describe_dataset(registry, "toy_cases", eng, fmt="json"))
    assert info["rows_in_copy"]["total_rows"] == 6
    assert info["dimension_values"]["year"] == {
        "column": "year",
        "first": 2022,
        "last": 2024,
        "count": 3,
        "from": "the loaded copy of the data",
    }  # never a list cut part way
    text = str(tools.describe_dataset(registry, "toy_cases", eng))
    assert "In the copy on this computer: 6 rows; year: 2022 to 2024 (3 values)" in text
    assert "(the loaded copy of the data): 2022 to 2024 (3 values)" in text
    bare = str(tools.describe_dataset(registry, "toy_cases", None))
    assert "In the copy on this computer: none yet" in bare


def test_profile_text_names_every_flag_value_with_its_rows() -> None:
    profile = {
        "total_rows": 4120,
        "rows_by_flag": {"m1_flag": {"(none)": 4000, "-": 120}},
        "periods": {"week": {"first": 1, "last": 52, "count": 52}},
    }
    assert (
        tools.profile_text(profile) == "4,120 rows; m1_flag: (none) 4,000, '-' 120; week: 1 to 52 (52 values)"
    )
    assert tools.profile_text(None) == ""


def test_query_sql_lists_the_real_columns_on_an_unknown_one(registry: Registry, lake: Path) -> None:
    eng = Engine(registry=registry, lake=lake)
    out = _json(tools.query_sql(eng, sql="SELECT state_name FROM toy_cases", fmt="json"))
    assert out["refused"] == "unknown_column"
    columns = out["available"]["toy_cases columns"]
    assert columns.split(", ") == [c.name for c in registry.get("toy_cases").contract.columns]
