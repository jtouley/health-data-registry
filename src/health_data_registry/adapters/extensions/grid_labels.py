"""Staging extension ``grid_labels``: the labels a printed report sets around each figure.

For records read cell by cell (https_file ``cells``), a figure's meaning is in other cells: the label at the start
of its row, the heading above its column, a date printed once on the sheet. ``lookups`` adds each of those to the
figure's own row, taken from the same file and sheet:

    args:
      same_sheet: [document_sha256, sheet_name]   # the fields that say which sheet of which file a cell is on
      row_field: sheet_row                        # the record's row number and column letter
      column_field: sheet_column
      value_field: value
      lookups:
        row_label:     [{column: A}]                          # column A, on the figure's own row
        column_header: [{header_rows: [16, 28]}]              # the figure's column, at the nearest heading row above
        data_as_of:    [{row: 2, column: G}]                  # one stated cell

A field takes the first of its rules whose every ``when`` pattern (RE2) matches, as ``label_columns`` does, and is
empty when none does or the cell is empty. ``columns`` then names what the labels stand for, with
``label_columns``' own rules, which may read the looked-up fields. One row stays one row, and every field the row
had is kept as sent.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Annotated

from pydantic import Field, StringConstraints, model_validator

from health_data_registry.adapters.extensions import (
    Extension,
    ExtensionLayoutRefused,
    StagingStep,
    label_columns,
    register,
)
from health_data_registry.source_config import Strict, safe_pattern
from health_data_registry.sql_quoting import quote_ident as _q

_Name = Annotated[str, StringConstraints(pattern=r"^[A-Za-z_][A-Za-z0-9_]{0,62}$")]
_Column = Annotated[str, StringConstraints(pattern=r"^[A-Z]{1,2}$")]
_Row = Annotated[int, Field(ge=1, le=100_000)]


class Lookup(Strict):
    """Where one label is: a row (stated, the nearest of ``header_rows`` at or above, else the figure's own) and a
    column (stated, else the figure's own)."""

    when: dict[_Name, str] = Field(default_factory=dict)
    row: _Row | None = None
    header_rows: list[_Row] = Field(default_factory=list, max_length=20)
    column: _Column | None = None

    @model_validator(mode="after")
    def _one_place(self) -> Lookup:
        for pattern in self.when.values():
            safe_pattern(pattern)
        if self.row is not None and self.header_rows:
            raise ValueError("a lookup names one row or header_rows, not both")
        if self.row is None and not self.header_rows and self.column is None:
            raise ValueError("a lookup points at another cell: give a row, header_rows or a column")
        return self


class Args(Strict):
    same_sheet: list[_Name] = Field(min_length=1, max_length=5)
    row_field: _Name
    column_field: _Name
    value_field: _Name
    lookups: dict[_Name, list[Lookup]] = Field(min_length=1, max_length=8)
    columns: dict[_Name, list[label_columns.Rule]] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _names(self) -> Args:
        if taken := sorted(set(self.lookups) & set(self.columns)):
            raise ValueError(f"{', '.join(taken)} is both a lookup and a column")
        if any(not rules for rules in self.lookups.values()):
            raise ValueError("every lookup has a rule")
        if self.columns:
            label_columns.Args(columns=self.columns)
        return self


def input_fields(args: Args) -> list[str]:
    read = {*args.same_sheet, args.row_field, args.column_field, args.value_field}
    read |= {f for rules in args.lookups.values() for r in rules for f in r.when}
    if args.columns:
        labels = label_columns.input_fields(label_columns.Args(columns=args.columns))
        read |= set(labels) - set(args.lookups)
    return sorted(read)


def _test(rule: Lookup) -> str:
    return " AND ".join(label_columns.matches(f"c.{_q(f)}", p) for f, p in rule.when.items()) or "TRUE"


def _target(args: Args, rule: Lookup) -> tuple[str, str]:
    own_row = f"TRY_CAST(c.{_q(args.row_field)} AS INTEGER)"
    if rule.header_rows:
        above = " ".join(f"WHEN {own_row} >= {n} THEN {n}" for n in sorted(rule.header_rows, reverse=True))
        row = f"CASE {above} END"
    else:
        row = own_row if rule.row is None else str(rule.row)
    column = f"c.{_q(args.column_field)}" if rule.column is None else label_columns.lit(rule.column)
    return row, column


def _join(args: Args, relation: str, n: int, name: str) -> tuple[str, str]:
    """One lookup as (the selected column, its join): the target cell is computed per figure, then matched."""
    rules = args.lookups[name]
    targets = [(_test(r), *_target(args, r)) for r in rules]
    row = " ".join(f"WHEN {test} THEN {r}" for test, r, _c in targets)
    column = " ".join(f"WHEN {test} THEN {c}" for test, _r, c in targets)
    alias = f"k{n}"
    keys = [f"{alias}.{_q(f)} IS NOT DISTINCT FROM c.{_q(f)}" for f in args.same_sheet]
    keys.append(f"TRY_CAST({alias}.{_q(args.row_field)} AS INTEGER) = CASE {row} END")
    keys.append(f"{alias}.{_q(args.column_field)} = CASE {column} END")
    select = f"{alias}.{_q(args.value_field)} AS {_q(name)}"
    # One label per cell, so a row kept twice never multiplies the figures that read it.
    cell = ", ".join(_q(f) for f in (*args.same_sheet, args.row_field, args.column_field))
    value = _q(args.value_field)
    labels = "".join(
        ["(SELECT ", cell, ", min(", value, ") AS ", value, " FROM ", relation, " GROUP BY ", cell, ")"]
    )
    return select, f"LEFT JOIN {labels} AS {alias} ON {' AND '.join(keys)}"


def staging(args: Args, relation: str, fields: Iterable[str]) -> StagingStep:
    fields = list(fields)
    have = set(fields)
    if missing := [f for f in input_fields(args) if f not in have]:
        raise ExtensionLayoutRefused(f"the table no longer has the fields {', '.join(missing)}")
    if clash := sorted((set(args.lookups) | set(args.columns)) & have):
        raise ExtensionLayoutRefused(f"the table already has a field named {', '.join(clash)}")
    parts = [_join(args, relation, n, name) for n, name in enumerate(args.lookups)]
    sql = "".join(
        [
            "(SELECT c.*, ",
            ", ".join(select for select, _j in parts),
            " FROM ",
            relation,
            " AS c ",
            " ".join(join for _s, join in parts),
            ")",
        ]
    )
    made = (*fields, *args.lookups)
    if args.columns:
        step = label_columns.staging(label_columns.Args(columns=args.columns), sql, made)
        sql, made = step.sql, step.fields
    return StagingStep(sql=sql, fields=made, rows_per_row=1)


EXTENSION = register(
    Extension(
        name="grid_labels",
        hook="staging",
        args_model=Args,
        run=staging,
        summary="For a report read cell by cell, adds each figure's printed row and column labels and the dates "
        "stated on its sheet, then what they stand for, by declared patterns; every cell is kept as sent.",
        input_fields=input_fields,
    )
)
