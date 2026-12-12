"""column_groups (hook staging): each declared group of printed columns becomes one row, in the shared projection.

A table that prints one block of columns per group (CDC's TB tables: 'No.', '(%)' and 'Rate' under each age group
or race and ethnicity, and one 'Total cases' column) is kept in the raw layer as the publisher printed it; staging
turns each printed row into one row per declared group, with ``key_field`` holding the group's key and each of
``value_names`` holding the text of the column the catalog names for it, exactly as published. A group the table
prints no column for under a value name (no rate for 'Unknown or missing') is declared with no column there, and that
value is empty on its rows: nothing is computed or filled in. The kept columns, and the metadata the adapter adds to
every row (its lowercase field names, e.g. document_url), are copied onto every row.

Every printed column is named in the catalog, never matched by a pattern, so a group whose columns are laid out
unlike the others (a total printed as one column) is read the same way. Refused: a declared column missing from the
file, a column matching ``covers`` that no group or kept column names (a new, renamed or extra group), any other
printed column the catalog doesn't name (it would be copied onto every group's row as if it were the group's), and a
key_field or value name that is also the name of a column copied onto every row. Declared cardinality: one input row
makes ``len(groups)`` rows.

wide_to_long reads ``<stub><key>`` names; this step is for tables headed the other way round, group above measure,
or with groups that do not all print the same columns.
"""

from __future__ import annotations

from collections.abc import Iterable

from pydantic import Field, field_validator, model_validator

from health_data_registry.adapters.extensions import Extension, ExtensionLayoutRefused, StagingStep, register
from health_data_registry.source_config import FIELD_NAME, Strict, match_whole, safe_pattern

MAX_GROUPS = 50
MAX_VALUES = 10


class Args(Strict):
    keep: list[str] = Field(min_length=1)
    key_field: str = Field(min_length=1)
    value_names: list[str] = Field(min_length=1, max_length=MAX_VALUES)
    # Each group's key, and for each value name the printed column holding it, or null where none is printed.
    groups: dict[str, list[str | None]] = Field(min_length=1, max_length=MAX_GROUPS)
    # Every printed column of a group matches this whole; a column matching it that no group names stops the load.
    covers: str

    @field_validator("covers")
    @classmethod
    def _pattern(cls, v: str) -> str:
        return safe_pattern(v)

    @model_validator(mode="after")
    def _layout(self) -> Args:
        if any(not k for k in self.groups):
            raise ValueError("every group has a non-empty key")
        if any(not n for n in self.value_names) or len(set(self.value_names)) != len(self.value_names):
            raise ValueError("value_names are non-empty and each given once")
        for key, cols in self.groups.items():
            if len(cols) != len(self.value_names):
                raise ValueError(
                    f"group {key!r} names {len(cols)} columns for {len(self.value_names)} value names; give one "
                    "per value name, null where the table prints none"
                )
            if all(c is None for c in cols):
                raise ValueError(f"group {key!r} names no printed column")
        read = self.group_columns()
        if len(set(read)) != len(read):
            raise ValueError("each printed column belongs to one group and one value name")
        if set(read) & set(self.keep):
            raise ValueError("a kept column is copied onto every row, so no group may read it too")
        out = [*self.keep, self.key_field, *self.value_names]
        if len(set(out)) != len(out):
            raise ValueError("the kept columns, key_field and the value names each need their own name")
        return self

    def group_columns(self) -> list[str]:
        """Every printed column a group reads, in catalog order."""
        return [c for cols in self.groups.values() for c in cols if c is not None]


def _q(ident: str) -> str:
    return '"' + ident.replace('"', '""') + '"'


def _lit(text: str) -> str:
    return "'" + text.replace("'", "''") + "'"


def input_fields(args: Args) -> list[str]:
    return [*args.keep, *args.group_columns()]


def explain_input(args: Args, field: str) -> tuple[str, str] | None:
    """For a group's column: the value name it lands in, and which group's value it holds."""
    for key, cols in args.groups.items():
        for name, col in zip(args.value_names, cols, strict=True):
            if col == field:
                return (
                    name,
                    f"the {name} of {args.key_field} = {key}, made into one row per {args.key_field} in staging",
                )
    return None


def _metadata(field: str) -> bool:
    """A field the adapter adds to every row itself (source_config.FIELD_NAME: lowercase, e.g. document_url),
    never a printed column."""
    return match_whole(FIELD_NAME, field) is not None


def check_fields(args: Args, present: Iterable[str]) -> None:
    """Refuse a layout this step would read wrongly: a missing declared column, a group's column the catalog
    doesn't name, or any other printed column the catalog doesn't name."""
    have = set(present)
    missing = [f for f in input_fields(args) if f not in have]
    if missing:
        raise ExtensionLayoutRefused(f"the table no longer has the columns {', '.join(missing)}")
    named = set(input_fields(args))
    extra = sorted(f for f in have if f not in named and match_whole(args.covers, f))
    if extra:
        raise ExtensionLayoutRefused(
            f"the table has {', '.join(extra)}, which no declared group reads; a renamed or extra group is not "
            "turned into rows"
        )
    unnamed = sorted(f for f in have if f not in named and not _metadata(f))
    if unnamed:
        raise ExtensionLayoutRefused(
            f"the table has {', '.join(unnamed)}, which neither keep nor a group names; it would be copied onto "
            "every group's row as if it were that group's"
        )


def staging(args: Args, relation: str, fields: Iterable[str]) -> StagingStep:
    fields = list(fields)
    check_fields(args, fields)
    read = args.group_columns()
    exclude = ", ".join(_q(c) for c in read)
    branches = []
    for key, cols in args.groups.items():
        values = ", ".join(
            f"{_q(col) if col is not None else 'CAST(NULL AS VARCHAR)'} AS {_q(name)}"
            for name, col in zip(args.value_names, cols, strict=True)
        )
        # Every name is quoted (_q) and every key a quoted literal (_lit); the parts are joined, not formatted.
        branches.append(" ".join(["SELECT * EXCLUDE (", exclude, "),", _lit(key), "AS", _q(args.key_field) + ",",
                                  values, "FROM wide"]))  # fmt: skip
    sql = "".join(["(WITH wide AS (SELECT * FROM ", relation, ") ", " UNION ALL ".join(branches), ")"])
    kept = [f for f in fields if f not in set(read)]
    clash = sorted({args.key_field, *args.value_names} & set(kept))
    if clash:
        raise ExtensionLayoutRefused(
            f"{', '.join(clash)} would name both a column copied onto every row and one this step makes"
        )
    return StagingStep(
        sql=sql,
        fields=(*kept, args.key_field, *args.value_names),
        rows_per_row=len(args.groups),
        key_fields=(args.key_field,),
    )


EXTENSION = register(
    Extension(
        name="column_groups",
        hook="staging",
        args_model=Args,
        run=staging,
        summary="Each declared group of printed columns becomes one row per group; every value is copied as "
        "published, and a value the table prints no column for is empty.",
        input_fields=input_fields,
        explain_input=explain_input,
    )
)
