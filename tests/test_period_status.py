"""How final a published row is, read from what each contract declares (idDimensions), never per source.

idDimensions.provisionalFlag names the column in which a publisher marks its provisional rows;
idDimensions.datasetStatus quotes a publisher's statement that holds for its whole table (issue #191). Synthetic
contracts only (hard rule 5).
"""

from __future__ import annotations

import copy
from functools import cache
from pathlib import Path
from typing import Any

import duckdb
import pytest
import yaml

from health_data_registry import transform_gen as tg
from health_data_registry.registry import Registry, RegistryError, load_registry, parse_contract
from health_data_registry.transform_gen import PERIOD_STATUS, UNMARKED_STATUS, period_status_sql

ROOT = Path(__file__).resolve().parents[1]

DOC: dict[str, Any] = {
    "apiVersion": "v3.2.0",
    "kind": "DataContract",
    "id": "toy",
    "version": "0.1.0",
    "status": "draft",
    "customProperties": [
        {"property": "unreliableRule", "value": {"kind": "none", "description": "None stated."}},
        {"property": "rawLoad", "value": {"mode": "snapshot"}},
    ],
    "schema": [
        {
            "name": "toy",
            "customProperties": [
                {"property": "totalRows", "value": "none"},
                {
                    "property": "idDimensions",
                    "value": {"condition": "cause", "period": "week", "provisionalFlag": None},
                },
            ],
            "properties": [
                {
                    "name": "cause",
                    "physicalType": "VARCHAR",
                    "logicalType": "string",
                    "description": "The cause.",
                    "customProperties": [{"property": "role", "value": "dimension"}],
                },
                {
                    "name": "pct",
                    "physicalType": "DOUBLE",
                    "logicalType": "number",
                    "description": "A percent.",
                    "customProperties": [{"property": "role", "value": "measure"}],
                },
                {
                    "name": "mark",
                    "physicalType": "VARCHAR",
                    "logicalType": "string",
                    "description": "The publisher's provisional mark.",
                    "customProperties": [{"property": "role", "value": "attribute"}],
                },
            ],
        }
    ],
}
STATEMENT = {
    "status": "provisional",
    "statement": "All data are provisional.",
    "source": "https://example.gov/a",
}


def _contract(**ids: Any) -> Any:
    doc = copy.deepcopy(DOC)
    doc["schema"][0]["customProperties"][1]["value"].update(ids)
    return parse_contract(doc, expected_id="toy")


def _cells(sql: str, rows: str = "") -> list[Any]:
    """The status SQL run over synthetic rows of the one column 'mark'."""
    return [r[0] for r in duckdb.connect().execute(f"SELECT {sql}" + rows).fetchall()]


@cache
def _registry() -> Registry:
    return load_registry(ROOT)


def _ids(raw: Any) -> dict[str, Any]:
    found = [p for p in raw["schema"][0].get("customProperties") or [] if p["property"] == "idDimensions"]
    return dict(found[0]["value"] or {}) if found else {}


def test_every_contract_s_declared_status_is_what_the_server_reads() -> None:
    """Whatever a contract declares in idDimensions is what every answer reads, for every source at once."""
    for ds in _registry().datasets.values():
        ids = _ids(ds.contract.raw)
        assert ds.contract.provisional_column == ids.get("provisionalFlag"), ds.id
        declared = ids.get("datasetStatus")
        got = ds.contract.dataset_status
        assert (got is None) == (declared is None), ds.id
        if got is not None and declared is not None:
            assert (got.status, got.statement, got.source) == tuple(declared[k] for k in STATEMENT), ds.id


def test_a_marked_row_keeps_the_publisher_s_mark_and_an_unmarked_one_is_never_called_final() -> None:
    sql = period_status_sql(_contract(provisionalFlag="mark"))
    assert sql is not None
    got = _cells(sql, " FROM (VALUES ('(provisional)'), (NULL), ('  '), ('it''s new')) t(mark)")
    assert got == [
        "provisional: the publisher marks this row '(provisional)'",
        UNMARKED_STATUS,
        UNMARKED_STATUS,
        "provisional: the publisher marks this row 'it's new'",
    ]
    assert "does not say an unmarked row is final" in UNMARKED_STATUS


def test_the_intermediate_model_carries_the_status_column_with_a_not_null_test() -> None:
    """The status is a column of each declaring source's intermediate model (dbt), not worked out in a tool."""
    for ds in tg.stored(_registry()):
        cols = {name: sql for name, _t, sql, _d in tg.derived_columns(ds.contract)}
        declared = ds.contract.provisional_column or ds.contract.dataset_status
        assert (PERIOD_STATUS in cols) == bool(declared), ds.id
        if declared:
            assert cols[PERIOD_STATUS] == period_status_sql(ds.contract), ds.id
            model = yaml.safe_load(tg.intermediate_yml(ds))["models"][0]
            (col,) = [c for c in model["columns"] if c["name"] == PERIOD_STATUS]
            assert col["data_tests"] == ["not_null"], ds.id


def test_a_dataset_wide_statement_is_quoted_with_its_source_on_every_row() -> None:
    sql = period_status_sql(_contract(datasetStatus=STATEMENT))
    assert sql is not None
    assert _cells(sql) == [
        "provisional: the publisher says of the whole dataset 'All data are provisional.' (https://example.gov/a)"
    ]


def test_no_declaration_means_no_status_column() -> None:
    assert period_status_sql(_contract()) is None
    assert PERIOD_STATUS not in {name for name, *_ in tg.derived_columns(_contract())}


@pytest.mark.parametrize(
    ("ids", "said"),
    [
        ({"provisionalFlag": "nope"}, "must name a VARCHAR column"),
        ({"provisionalFlag": "pct"}, "must name a VARCHAR column"),
        ({"datasetStatus": {**STATEMENT, "statement": ""}}, "quoted"),
        ({"datasetStatus": {**STATEMENT, "status": "final"}}, "status (provisional)"),
        ({"datasetStatus": {**STATEMENT, "source": "http://example.gov/a"}}, "https source"),
        ({"datasetStatus": "provisional"}, "must be a mapping"),
        ({"provisionalFlag": "mark", "datasetStatus": STATEMENT}, "declare one of them"),
    ],
)
def test_a_declaration_the_server_cannot_read_fails_at_load(ids: dict[str, Any], said: str) -> None:
    with pytest.raises(RegistryError) as e:
        _contract(**ids)
    assert said in str(e.value)


def test_id_dimensions_must_be_a_mapping() -> None:
    doc = copy.deepcopy(DOC)
    doc["schema"][0]["customProperties"][1]["value"] = ["provisional"]
    with pytest.raises(RegistryError, match="idDimensions value must be a mapping"):
        parse_contract(yaml.safe_load(yaml.safe_dump(doc)), expected_id="toy")
