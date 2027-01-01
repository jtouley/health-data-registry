"""Unit tests for the field_by_value staging extension (adapters/extensions/field_by_value.py)."""

from __future__ import annotations

import json

import duckdb
import pytest

from health_data_registry.adapters.extensions import ExtensionLayoutRefused, field_by_value


def test_field_by_value_copies_the_field_each_rows_table_publishes() -> None:
    args = field_by_value.Args(by="worksheet", fields={"cases": {"Old": "A", "New": "B (alias)"}})
    con = duckdb.connect()
    con.execute('CREATE TABLE raw ("worksheet" VARCHAR, "A" VARCHAR, "B (alias)" VARCHAR)')
    con.execute("INSERT INTO raw VALUES ('Old', '1', NULL), ('New', NULL, ' 2 '), ('Other', '3', '4')")
    step = field_by_value.staging(args, "raw", field_by_value.input_fields(args))
    assert step.rows_per_row == 1 and step.fields == ("worksheet", "A", "B (alias)", "cases")
    got = con.execute(f"SELECT worksheet, cases FROM {step.sql} ORDER BY ALL").fetchall()
    assert got == [("New", " 2 "), ("Old", "1"), ("Other", None)]


def test_field_by_value_makes_no_field_whose_published_fields_are_all_gone() -> None:
    args = field_by_value.Args(by="worksheet", fields={"cases": {"Old": "A"}, "flag": {"Old": "A flag"}})
    step = field_by_value.staging(args, "raw", ["worksheet", "A"])
    assert step.fields == ("worksheet", "A", "cases")
    con = duckdb.connect()
    con.execute('CREATE TABLE raw ("worksheet" VARCHAR, "A" VARCHAR)')
    con.execute("INSERT INTO raw VALUES ('Old', '1')")
    assert con.execute(f"SELECT flag FROM {step.sql}").fetchall() == [(None,)]
    with pytest.raises(ExtensionLayoutRefused, match="no field worksheet"):
        field_by_value.staging(args, "raw", ["A"])
    with pytest.raises(ExtensionLayoutRefused, match="already has a field"):
        field_by_value.staging(args, "raw", ["worksheet", "cases"])


@pytest.mark.parametrize("fields", [{"cases": {}}, {"Cases": {"Old": "A"}}, {"cases": {"Old": 'a "b"'}}])
def test_field_by_value_refuses_names_sql_cannot_hold(fields: dict[str, dict[str, str]]) -> None:
    with pytest.raises(ValueError):
        field_by_value.Args(by="worksheet", fields=json.loads(json.dumps(fields)))
