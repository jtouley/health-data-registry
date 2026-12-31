"""field_by_value (hook staging): one field made from whichever published field holds it on each row.

For a source whose figure is published under a different field name per table: a dashboard with a worksheet for
each figure, or one that was rebuilt and renamed its fields while the earlier reads are still kept. ``by`` names
the field that says which table a row came from (the Tableau adapter's ``worksheet``); ``fields`` maps each new
field to the published field it is read from for each value of ``by``::

    args:
      by: worksheet
      fields:
        cases: {Case count: "SUM(Cases)", County Map: "SUM(c_Total Cases) (alias)"}

The text is copied as it is, never changed or computed, and the published fields are handed on. A row whose
``by`` value a field doesn't name has no value there. A field none of whose published fields is in the load is
empty and not counted among the step's fields, so the contract's check for a missing field sees it. One row in,
one row out.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Final

from pydantic import Field, field_validator

from health_data_registry.adapters.extensions import (
    Extension,
    ExtensionLayoutRefused,
    StagingStep,
    part_names,
    register,
)
from health_data_registry.source_config import Strict
from health_data_registry.sql_quoting import quote_ident, quote_literal

_NAME: Final = r"^[^\"{}\x00-\x1f]{1,100}$"  # text generated SQL can quote and dbt won't read as its own


class Args(Strict):
    by: str = Field(pattern=_NAME)
    fields: dict[str, dict[str, str]] = Field(min_length=1, max_length=12)

    @field_validator("fields")
    @classmethod
    def _fields(cls, v: dict[str, dict[str, str]]) -> dict[str, dict[str, str]]:
        part_names("field_by_value", list(v))
        for name, sources in v.items():
            if not sources or len(sources) > 12:
                raise ValueError(f"field_by_value: {name} names one to 12 published fields")
            for text in (*sources, *sources.values()):
                if not text or any(c in text for c in '"{}') or not text.isprintable() or len(text) > 100:
                    raise ValueError("field_by_value takes printable names with no quote or brace")
        return v


def staging(args: Args, relation: str, fields: Iterable[str]) -> StagingStep:
    fields = list(fields)
    if args.by not in fields:
        raise ExtensionLayoutRefused(f"the load has no field {args.by}, which says where each row came from")
    taken = sorted({f.casefold() for f in fields} & set(args.fields))
    if taken:
        raise ExtensionLayoutRefused(
            f"the load already has a field named {', '.join(taken)}, which this step would make"
        )
    made, columns = [], []
    for name, sources in args.fields.items():
        cases = [
            f"WHEN {quote_literal(value)} THEN {quote_ident(source)}"
            for value, source in sources.items()
            if source in fields
        ]
        if not cases:
            # An empty column, so a contract that reads it still can; not among the step's fields, so a column the
            # contract requires is flagged as missing from the load.
            columns.append(f"CAST(NULL AS VARCHAR) AS {quote_ident(name)}")
            continue
        made.append(name)
        columns.append(f"CASE {quote_ident(args.by)} {' '.join(cases)} END AS {quote_ident(name)}")
    # Every name is quoted and every text is a quoted literal; relation is the caller's own relation.
    sql = "(" + " ".join(["SELECT", ", ".join(["*", *columns]), "FROM", relation]) + ")"
    return StagingStep(sql=sql, fields=(*fields, *made), rows_per_row=1)


def input_fields(args: Args) -> list[str]:
    return list(dict.fromkeys([args.by, *(s for sources in args.fields.values() for s in sources.values())]))


EXTENSION = register(
    Extension(
        name="field_by_value",
        hook="staging",
        args_model=Args,
        run=staging,
        summary="One field made from whichever published field holds it on each row, by the table the row came "
        "from; each value is copied as published.",
        input_fields=input_fields,
    )
)
