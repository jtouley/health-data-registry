"""What a loaded copy holds, counted (Engine.row_profile), and query_sql naming the real columns on a bad one."""

from __future__ import annotations

import dataclasses
from pathlib import Path
from typing import Any

import pytest

from health_data_registry import tools
from health_data_registry.query import NO_FLAG, Engine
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
    assert "In the loaded copy: 6 rows; year: 2022 to 2024 (3 distinct values)" in text
    assert "(the loaded copy of the data): 2022 to 2024 (3 distinct values)" in text
    bare = str(tools.describe_dataset(registry, "toy_cases", None))
    assert "In the loaded copy: no copy loaded yet; rows are counted once one is." in bare


def test_profile_text_names_every_flag_value_with_its_rows() -> None:
    profile = {
        "total_rows": 4120,
        "rows_by_flag": {"m1_flag": {NO_FLAG: 4000, "-": 120}},
        "periods": {
            "week": {"first": 1, "last": 52, "count": 52},
            "year": {"first": 2019, "last": 2024, "count": 5},
        },
    }
    assert tools.profile_text(profile) == (
        "4,120 rows; m1_flag: 4,000 with no flag, 120 rows marked '-'; week: 1 to 52 (52 distinct values); "
        "year: 2019 to 2024 (5 distinct values; 1 missing between them)"
    )
    assert tools.profile_text(None) == ""


def _with_flag(registry: Registry) -> Registry:
    """toy_cases with its first column declared a flag column, '-' meaning no report received."""
    ds = registry.get("toy_cases")
    first, *rest = ds.contract.columns
    flagged = dataclasses.replace(first, flag_codes=(("-", "no report received"),))
    ds = dataclasses.replace(ds, contract=dataclasses.replace(ds.contract, columns=(flagged, *rest)))
    return dataclasses.replace(registry, datasets={**registry.datasets, "toy_cases": ds})


def test_profile_text_gives_each_flag_code_its_contract_meaning(registry: Registry) -> None:
    ds = _with_flag(registry).get("toy_cases")
    col = ds.contract.columns[0]
    code, meaning = col.flag_codes[0]
    profile = {"total_rows": 3, "rows_by_flag": {col.name: {code: 2, NO_FLAG: 1}}, "periods": {}}
    assert tools.profile_text(profile, ds) == (
        f"3 rows; {col.name}: 2 rows marked '{code}' ({meaning}), 1 with no flag"
    )


def test_the_profile_adds_null_and_empty_flags_together(
    registry: Registry, lake: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    flagged = _with_flag(registry)
    eng = Engine(registry=flagged, lake=lake)
    col = flagged.get("toy_cases").contract.columns[0]

    def read(dataset_id: str, sql: str, timeout_s: float) -> list[tuple[Any, ...]]:
        if "GROUP BY" in sql:
            return [
                (None, 4),
                ("", 1),
                ("-", 1),
            ]  # the larger no-flag group first, as ORDER BY count DESC gives
        return [(6, 2022, 2024, 3)]

    monkeypatch.setattr(eng, "_read_loaded", read)
    profile = eng.row_profile("toy_cases")
    assert profile is not None
    assert profile["rows_by_flag"][col.name] == {NO_FLAG: 5, "-": 1}
    assert sum(profile["rows_by_flag"][col.name].values()) == profile["total_rows"]


def test_the_profile_is_counted_once_per_copy(
    registry: Registry, lake: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    eng = Engine(registry=registry, lake=lake)
    first = eng.row_profile("toy_cases")
    calls: list[str] = []

    def read(dataset_id: str, sql: str, timeout_s: float) -> None:
        calls.append(sql)

    monkeypatch.setattr(eng, "_read_loaded", read)
    assert eng.row_profile("toy_cases") == first
    assert calls == []


def test_query_sql_lists_the_real_columns_on_an_unknown_one(registry: Registry, lake: Path) -> None:
    eng = Engine(registry=registry, lake=lake)
    out = _json(tools.query_sql(eng, sql="SELECT state_name FROM toy_cases", fmt="json"))
    assert out["refused"] == "unknown_column"
    columns = out["available_columns"]["toy_cases"]
    assert columns.split(", ") == [c.name for c in registry.get("toy_cases").contract.columns]
    assert out["next_step"] == "Ask again with one of the columns listed below (available_columns)."
    text = str(tools.query_sql(eng, sql="SELECT state_name FROM toy_cases"))
    assert "The columns each source the query reads has.\navailable_columns: toy_cases: " in text


def test_a_source_named_only_in_a_string_gets_no_column_list(registry: Registry) -> None:
    assert tools._columns_named(registry, "SELECT 'toy_cases' AS x -- toy_cases") == {}
    assert list(tools._columns_named(registry, "SELECT x FROM toy_cases")) == ["toy_cases"]


def test_a_text_time_dimension_is_still_listed_value_by_value(registry: Registry, lake: Path) -> None:
    # A season such as '2024-25' sorts by letter: its first and last would mislead, so its values are listed.
    ds = registry.get("toy_cases")
    cols = tuple(
        dataclasses.replace(c, logical_type="string") if c.name == "year" else c for c in ds.contract.columns
    )
    ds = dataclasses.replace(ds, contract=dataclasses.replace(ds.contract, columns=cols))
    text_years = dataclasses.replace(registry, datasets={**registry.datasets, "toy_cases": ds})
    eng = Engine(registry=text_years, lake=lake)
    profile = eng.row_profile("toy_cases")
    assert profile is not None and profile["periods"] == {}
    dv = tools.dimension_values(ds, eng, profile)["year"]
    assert dv["values"] == [2022, 2023, 2024] and "first" not in dv
