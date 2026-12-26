"""One stored source's synthetic fixture run through its staging, intermediate and mart SQL in memory, and a plain
Python reading of the same cells to check the result against (tests/test_every_source_read.py).

The oracle reads the publisher's text by the contract's declarations alone. It never calls staging.py's or
transform_gen's SQL for an expected value, so a wrong cast there can't agree with itself.
"""

from __future__ import annotations

import datetime as dt
import functools
import json
import re
from decimal import Decimal
from pathlib import Path
from typing import Any

import duckdb
import yaml

from health_data_registry import staging
from health_data_registry import transform_gen as tg
from health_data_registry.live import _insert
from health_data_registry.registry import Column, Contract, Dataset, Registry, load_registry
from tests.model_sql_helpers import render
from tests.raw_layer_helpers import FIXTURES, REPO

NUMBER = re.compile(r"\s*[-+]?(\d+(\.\d*)?|\.\d+)([eE][-+]?\d+)?\s*")
NUMERIC = ("BIGINT", "INTEGER", "DOUBLE")


@functools.cache
def registry() -> Registry:
    """One registry for the module: nothing here changes it, and each load_registry call would copy it."""
    return load_registry(REPO)


WITH_FIXTURE = tuple(sorted(ds.id for ds in tg.stored(registry()) if (FIXTURES / ds.id).is_dir()))


def records_of(dataset_id: str) -> list[dict[str, Any]]:
    """The fixture load LATEST names, as dbt reads it."""
    latest = (FIXTURES.parent / "datasets" / dataset_id / "LATEST").read_text(encoding="utf-8").strip()
    text = (FIXTURES / dataset_id / f"{latest}.ndjson").read_text(encoding="utf-8")
    return [json.loads(line) for line in text.splitlines() if line.strip()]


def number(c: Column, text: str) -> Decimal | None:
    """The publisher's text as a number, or None: digit grouping, parentheses and a percent sign only where the contract says."""
    if c.in_parentheses:
        text = re.sub(r"^\s*\(([^()]*)\)\s*$", r"\1", text)
    if c.thousands_separator:
        sep = re.escape(c.thousands_separator)
        if re.fullmatch(rf"\s*-?\d{{1,3}}({sep}\d{{3}})+(\.\d+)?\s*", text):
            text = text.replace(c.thousands_separator, "")
    if c.percent_sign and text.rstrip().endswith("%") and NUMBER.fullmatch(text.rstrip()[:-1]):
        text = text.rstrip()[:-1]
    return Decimal(text.strip()) if NUMBER.fullmatch(text) else None


def _moment(c: Column, text: str) -> dt.date | None:
    try:
        when = (
            dt.datetime.strptime(text.strip(), c.date_format)
            if c.date_format
            else dt.datetime.fromisoformat(text.strip())
        )
    except ValueError:
        return None
    if when.tzinfo:
        when = when.astimezone(dt.UTC).replace(tzinfo=None)  # DuckDB's TIMESTAMP holds UTC without a zone
    return when.date() if c.physical_type == "DATE" else when


def read_cell(contract: Contract, c: Column, sent: str | None) -> Any:
    """What a typed cell of column `c` should hold for the publisher's text `sent`."""
    stripped = (sent or "").strip()
    flagged = next((n for n in contract.columns if n.name == c.flag_for), None) if c.inline_codes else None
    if flagged is not None and flagged.source_field == c.source_field:
        # Codes written where the number would be: the flag keeps any text the number column couldn't hold.
        return stripped if stripped and read_cell(contract, flagged, sent) is None else None
    if sent is None or stripped in c.missing_codes:
        return None
    if c.physical_type == "VARCHAR":
        return None if c.required and not stripped else sent
    return _typed_value(c, stripped) if stripped else None


def _typed_value(c: Column, text: str) -> Any:
    if c.physical_type == "BOOLEAN":
        return {"true": True, "false": False}.get(text.lower())
    if c.physical_type in ("DATE", "TIMESTAMP"):
        return _moment(c, text)
    value = number(c, text)
    if value is None:
        return None
    if c.physical_type == "DOUBLE":
        return float(value)
    return int(value) if value == value.to_integral_value() else None


def mart_of(ds: Dataset) -> tuple[str, str] | None:
    """(model name, SQL) of the source's own fct_ or dim_ mart: generated from its contract, else the hand-written
    file. None where there is none."""
    for name in (f"fct_{ds.id}", f"dim_{ds.id}"):
        for path, contract in model_contracts():
            if contract.id == name and tg.mart_source(contract) == ds.id:
                return name, tg.mart_sql(contract, path.as_posix(), registry())
        written = REPO / tg.MODELS_DIR / "marts" / f"{name}.sql"
        if written.exists():
            return name, written.read_text(encoding="utf-8")
    return None


@functools.cache
def model_contracts() -> tuple[tuple[Path, Contract], ...]:
    return tuple(tg.model_contracts(REPO))


@functools.cache
def _project() -> tuple[str, dict[str, Any]]:
    """The dbt project's macros that marts call, and its vars."""
    macros = (REPO / "transform" / "macros" / "value_status.sql").read_text(encoding="utf-8")
    project = yaml.safe_load((REPO / "transform" / "dbt_project.yml").read_text(encoding="utf-8"))
    return macros, project["vars"]


def _sql(text: str) -> str:
    macros, variables = _project()
    return render(text, ref=lambda name: f'"{name}"', source='"raw"', variables=variables, prelude=macros)


def _stand_ins(con: duckdb.DuckDBPyConnection, ds: Dataset, mart_sql: str) -> None:
    """The other relations a mart joins: the real MMWR calendar, and empty tables for dim_place and the source's
    place keys, so a join adds no row and no key."""
    refs = set(re.findall(r"ref\('(\w+)'\)", mart_sql))
    if "mmwr_calendar" in refs:
        calendar = (REPO / tg.MODELS_DIR / "reference" / "mmwr_calendar.sql").read_text(encoding="utf-8")
        con.execute(f"CREATE TABLE mmwr_calendar AS {_sql(calendar)}")
    if "dim_place" in refs:
        con.execute("CREATE TABLE dim_place (place_key VARCHAR)")
    keys = tg.place_key_model_name(ds)
    if keys in refs:
        con.execute(
            f'CREATE TABLE "{keys}" AS SELECT *, NULL::VARCHAR AS place_key FROM "int_{ds.id}" LIMIT 0'
        )


class Run:
    """One source's fixture through raw, stg_, int_ and its mart. Every raw record carries its own tag in
    _raw_sha256, which each layer passes through, so a row is followed however the SQL orders it.

    Three copies of the first data row are added, with every measure set to "0", to nothing and to its missing code,
    so each is seen whatever the fixture holds. A column a staging extension makes has no raw cell of its own, so its
    copies are made in the staged table instead.
    """

    def __init__(self, ds: Dataset, records: list[dict[str, Any]] | None = None) -> None:
        self.ds, self.contract = ds, ds.contract
        self.made = staging.made_fields(ds.entry)
        self.per_row = staging.staged_source(ds.entry, "raw", None)[2]
        self.mart = mart_of(ds)
        self.measures = self._measures()
        self.records = records if records is not None else records_of(ds.id)
        self.con = duckdb.connect()
        fields = sorted({k for r in self.records for k in r} | {c.source_field for c in ds.contract.columns})
        self.con.execute(
            "CREATE TABLE raw ("
            + ", ".join(f"{tg._q(f)} VARCHAR" for f in [*fields, "_snapshot_id", "_raw_sha256"])
            + ")"
        )
        self.fields = fields
        data = self._data_rows()
        first = data[0]
        self.sent = {f"row{i}": r for i, r in enumerate(data)}
        raw_blanked = [c for c in self.measures if c.source_field not in self.made]
        for tag, cell in (("zero", "0"), ("blank", "")):
            self.sent[tag] = {**first, **{c.source_field: cell for c in raw_blanked}}
        coded = {c.source_field: c.missing_codes[0] for c in raw_blanked if c.missing_codes}
        self.sent["coded"] = {**self.sent["blank"], **coded}
        others = [r for r in self.records if r not in data]
        self._load({**self.sent, **{f"other{i}": r for i, r in enumerate(others)}})
        self.con.execute(f'CREATE TABLE "stg_{ds.id}" AS {_sql(tg.staging_sql(ds))}')
        self._copy_made_columns()
        self.con.execute(f'CREATE TABLE "int_{ds.id}" AS {_sql(tg.intermediate_sql(ds))}')
        if self.mart:
            _stand_ins(self.con, ds, self.mart[1])
            self.con.execute(f"CREATE TABLE mart AS {_sql(self.mart[1])}")

    def _measures(self) -> list[Column]:
        """The source's numeric measures, and every column a mart status asks about."""
        asked = set(self.statuses().values())
        return [
            c
            for c in self.contract.columns
            if c.name in asked or (c.role == "measure" and c.physical_type in NUMERIC)
        ]

    def _data_rows(self) -> list[dict[str, Any]]:
        """The records staging makes rows from: all of them, but for a source whose extension picks them."""
        where = staging.raw_rows_where(self.ds.entry)
        if where is None:
            return self.records
        self._load({str(i): r for i, r in enumerate(self.records)})
        picked = self.con.execute(f"SELECT _raw_sha256 FROM raw WHERE {where}").fetchall()
        self.con.execute("DELETE FROM raw")
        return [self.records[i] for i in sorted(int(t) for (t,) in picked)]

    def _load(self, tagged: dict[str, dict[str, Any]]) -> None:
        rows = [
            [*(None if r.get(f) is None else str(r[f]) for f in self.fields), "snapshot", tag]
            for tag, r in tagged.items()
        ]
        _insert(self.con, "raw", [*self.fields, "_snapshot_id", "_raw_sha256"], rows)

    def _copy_made_columns(self) -> None:
        made = [c for c in self.measures if c.source_field in self.made]
        if not made:
            return
        table = f'"stg_{self.ds.id}"'
        for tag, value in (("zero", "0"), ("blank", "NULL")):
            put = ", ".join(f"{value} AS {tg._q(c.name)}" for c in made)
            put += f", '{tag}' AS _raw_sha256"
            self.con.execute(f"DELETE FROM {table} WHERE _raw_sha256 = '{tag}'")
            self.con.execute(
                f"INSERT INTO {table} SELECT * REPLACE ({put}) FROM {table} WHERE _raw_sha256 = 'row0'"
            )

    def statuses(self) -> dict[str, str]:
        """Each mart column whose derivedBy says 'published' exactly where one column is filled: status -> column."""
        found = {name: _published_where(cu.get(tg.DERIVED_BY) or {}) for name, cu in self._mart_properties()}
        return {name: column for name, column in found.items() if column is not None}

    def _mart_properties(self) -> list[tuple[str, dict[str, Any]]]:
        """(name, customProperties) of each column the mart's contract declares."""
        for _path, contract in model_contracts():
            if self.mart and contract.id == self.mart[0]:
                props = contract.raw["schema"][0]["properties"]
                return [(str(p["name"]), tg._custom_props(p)) for p in props]
        return []

    def rows(self, table: str) -> list[dict[str, Any]]:
        cursor = self.con.execute(f'SELECT * FROM "{table}"')
        names = [d[0] for d in cursor.description]
        return [dict(zip(names, row, strict=True)) for row in cursor.fetchall()]

    def mart_columns(self) -> dict[str, str]:
        """The mart's columns that carry a source column through: mart name -> source column name."""
        pairs = ((name, str(cu.get("sourceField") or name), cu) for name, cu in self._mart_properties())
        names = self.contract.column_names
        return {name: src for name, src, cu in pairs if tg.DERIVED_BY not in cu and src in names}


def _published_where(spec: dict[str, Any]) -> str | None:
    """The column of a derivedBy that says 'published' exactly where that column is filled: 'filled, then published'
    or 'not filled, then something else; otherwise published'."""
    cases = spec.get("cases") or []
    if not cases:
        return None
    when, then, otherwise = cases[0]["when"], cases[0]["then"], spec.get("otherwise")
    filled = when.get("filled") is True and then == "published" and otherwise != "published"
    empty = (
        when.get("filled") is False and len(cases) == 1 and then != "published" and otherwise == "published"
    )
    return str(when["column"]) if filled or empty else None
