"""codebook_decode (hook staging): integer codes decoded by the publisher's own codebook, sent in the same load.

For a publisher whose data rows hold only integer codes and whose codebook comes in the same refresh as records of
their own (AtlasPlus: ``sourcedata`` rows and the ``varvals`` of ``getInitData/0``, ADR 0023 section 5). The raw
layer keeps both kinds of record as sent. Staging keeps every data row, each of its fields as sent, and adds one label
field per declared code field: the codebook's label for that code, found by a join on the code and the code's
variable type. So a year id can't decode a race position, even if CDC reused a number across types.

Nothing is guessed (hard rule 1). A code the codebook doesn't list keeps its code, and its label says so in plain
words ("not in CDC's codebook of 2026-12-12: code 999", the codebook's own fetch date). A contract rule of warning
severity counts such rows, so one new code never holds back the rest (ADR 0018). An empty code (null, or only
spaces) leaves its label empty. A load whose data rows have a code but no codebook record at all is refused: every
label would read "not in the codebook", which says the catalog's codebook_kind or the publisher's answer changed,
not that every code is new. The codebook's records are not data rows, so they are not staged: they stay in the raw layer and in the
snapshot's provenance beside the data they decoded (ADR 0017).

Declared cardinality: one data row in, one row out. The core counts the data rows (``kind_field`` equal to
``data_kind``) and refuses a load whose staged count differs, and refuses one with any record of another kind
(neither ``data_kind`` nor ``codebook_kind``, or none), so no record is left unstaged without notice. A codebook that lists one code twice under one type
would repeat rows, so it stops the load rather than pick a label.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Annotated

from pydantic import Field, model_validator

from health_data_registry.adapters.extensions import Extension, ExtensionLayoutRefused, StagingStep, register
from health_data_registry.source_config import ROW_FIELD_RESERVED, Strict

_NAME = r"^[^\"\x00-\x1f]{1,64}$"  # a field name generated SQL can quote
_VALUE = r"^[^'\x00-\x1f]{1,64}$"  # a value generated SQL can write as a literal
_ASOF = "_codebook_decode_as_of"  # the step's own working column
_Field = Annotated[str, Field(pattern=_NAME)]


class Decode(Strict):
    """One code field: the variable type its codes must have in the codebook, and the label field it adds."""

    field: str = Field(pattern=_NAME)
    type: str = Field(pattern=_VALUE)
    into: str = Field(pattern=_NAME)


class Args(Strict):
    kind_field: str = Field(pattern=_NAME)
    data_kind: str = Field(pattern=_VALUE)
    codebook_kind: str = Field(pattern=_VALUE)
    code_field: str = Field(pattern=_NAME)
    type_field: str = Field(pattern=_NAME)
    label_field: str = Field(pattern=_NAME)
    # The codebook record's fetch time (ISO text): its date names the codebook an unknown code is missing from.
    as_of_field: str = Field(pattern=_NAME)
    # The publisher, as the unknown-code label names it ("not in CDC's codebook of ...").
    publisher: str = Field(pattern=_VALUE)
    decode: list[Decode] = Field(min_length=1, max_length=32)
    # Positional value fields named for what they hold, from the same structural fact as the code positions
    # ({p09: cases}): a data row's names say which field is its count, so the row guard can tell a table of counts
    # from one row per case (hard rule 4). Each value is handed on as sent.
    names: dict[_Field, _Field] = Field(default_factory=dict, max_length=32)

    @model_validator(mode="after")
    def _distinct(self) -> Args:
        if self.data_kind == self.codebook_kind:
            raise ValueError("data_kind and codebook_kind are two different record kinds")
        codebook = [self.code_field, self.type_field, self.label_field]
        if len(set(codebook)) != 3:
            raise ValueError("code_field, type_field and label_field are three different fields")
        out = [
            *(d.field for d in self.decode),
            *(d.into for d in self.decode),
            *self.names,
            *self.names.values(),
        ]
        if len(set(out)) != len(out):
            raise ValueError("each code field, label field, named field and new name appears once")
        clash = sorted(set(out) & {self.kind_field, *codebook, self.as_of_field, _ASOF, *ROW_FIELD_RESERVED})
        if clash:
            raise ValueError(
                f"{', '.join(clash)} can't be a code or label field: the step reads it to tell the records apart, "
                "reads it from the codebook or works with it"
            )
        return self


def _q(ident: str) -> str:
    """A DuckDB identifier, with every quote doubled."""
    return '"' + '""'.join(ident.split('"')) + '"'


def _lit(value: str) -> str:
    """A SQL string literal, with every apostrophe doubled."""
    return "'" + "''".join(value.split("'")) + "'"


def input_fields(args: Args) -> list[str]:
    fields = [args.kind_field, args.code_field, args.type_field, args.label_field, args.as_of_field]
    return list(dict.fromkeys([*fields, *(d.field for d in args.decode), *args.names]))


def explain_input(args: Args, field: str) -> tuple[str, str] | None:
    """Each code field is kept as sent and decoded into its label field; a named field lands under its name."""
    if field in args.names:
        return (args.names[field], f"position {field}, named {args.names[field]} and kept as sent")
    for d in args.decode:
        if field == d.field:
            return (
                d.into,
                f"a code of variable type {d.type}, kept as sent and decoded by the {args.publisher} codebook "
                "records in the same load",
            )
    return None


def check_fields(args: Args, present: Iterable[str]) -> None:
    """Refuse a load this step would misread: one without a field it reads, or one that already has a label field
    it adds or the name it works with."""
    have = set(present)
    missing = [f for f in input_fields(args) if f not in have]
    if missing:
        raise ExtensionLayoutRefused(
            f"the load no longer has the field{'s' if len(missing) > 1 else ''} {', '.join(missing)}; the publisher "
            "may have changed its answer or codebook, so check them and the catalog entry's codebook_decode"
        )
    added = sorted({*(d.into for d in args.decode), *args.names.values()} & have)
    if added:
        raise ExtensionLayoutRefused(
            f"the load already has {'fields' if len(added) > 1 else 'a field'} named {', '.join(added)}, which this "
            "step would add; give the step's into another name in the catalog entry"
        )
    if _ASOF in have:
        raise ExtensionLayoutRefused(
            f"the load already has a field named {_ASOF}, which this step uses while it works; this extension "
            "can't read this load"
        )


def data_rows(args: Args) -> str:
    """The predicate that picks the data rows out of the raw relation: the rows this step stages."""
    return f"{_q(args.kind_field)} = {_lit(args.data_kind)}"


def codebook_rows(args: Args) -> str:
    """The predicate that picks the codebook records: kept in the raw layer, not staged."""
    return f"{_q(args.kind_field)} = {_lit(args.codebook_kind)}"


def staging(args: Args, relation: str, fields: Iterable[str]) -> StagingStep:
    fields = list(fields)
    check_fields(args, fields)
    kind, code, vtype, label = (
        _q(f) for f in (args.kind_field, args.code_field, args.type_field, args.label_field)
    )
    of_codebook = " ".join(["FROM", relation, "WHERE", kind, "=", _lit(args.codebook_kind)])
    codebook = " ".join(["(SELECT", f"{code}, {vtype}, {label}", of_codebook + ")"])
    # The codebook's date, 'no date' when its records carry none; NULL only when the load has no codebook record.
    dated = f"coalesce(left(min({_q(args.as_of_field)}), 10), 'no date')"
    as_of = " ".join(
        ["(SELECT", f"CASE WHEN count(*) > 0 THEN {dated} END AS {_q(_ASOF)}", of_codebook + ")"]
    )
    refused = _lit(
        f"codebook_decode: the load has coded data rows but no {args.publisher} codebook records "
        f"(kind {args.codebook_kind}); check the catalog entry's codebook_kind and the publisher's answer"
    )
    unknown = _lit(f"not in {args.publisher}'s codebook of ")
    # Every data row's own fields pass through as sent; the codebook's fields, empty on a data row, are left out.
    renamed = "".join([" RENAME (", ", ".join(f"{_q(k)} AS {_q(v)}" for k, v in args.names.items()), ")"])
    cols = [f"d.* EXCLUDE ({code}, {vtype}, {label})" + (renamed if args.names else "")]
    joins = []
    for i, d in enumerate(args.decode):
        c = f"c{i}"
        cols.append(
            # A code the codebook lists keeps its label as sent, an empty one included; only an unmatched code is
            # labelled as missing from the codebook.
            f"CASE WHEN nullif(trim(d.{_q(d.field)}), '') IS NULL THEN NULL WHEN {c}.{code} IS NOT NULL THEN {c}.{label} "
            f"WHEN a.{_q(_ASOF)} IS NULL THEN error({refused}) "
            f"ELSE {unknown} || a.{_q(_ASOF)} || ': code ' || d.{_q(d.field)} END AS {_q(d.into)}"
        )
        joins.append(
            f"LEFT JOIN {codebook} {c} ON {c}.{code} = d.{_q(d.field)} AND {c}.{vtype} = {_lit(d.type)}"
        )
    # Every name is quoted (_q) and every value written as a literal (_lit); the arguments' patterns refuse
    # quotes and control characters. relation is the caller's own relation, as for every staging step.
    data = " ".join(["(SELECT * FROM", relation, "WHERE", data_rows(args) + ")"])
    sql = " ".join(["(SELECT", ", ".join(cols), "FROM", data, "d CROSS JOIN", as_of, "a", *joins]) + ")"
    dropped = {args.code_field, args.type_field, args.label_field}
    out = (*(args.names.get(f, f) for f in fields if f not in dropped), *(d.into for d in args.decode))
    return StagingStep(
        sql=sql,
        fields=out,
        rows_per_row=1,
        raw_rows_where=data_rows(args),
        raw_rows_set_aside=codebook_rows(args),
    )


EXTENSION = register(
    Extension(
        name="codebook_decode",
        hook="staging",
        args_model=Args,
        run=staging,
        summary="Adds the publisher's own label beside each integer code, from its codebook records in the same "
        "load (matched on the code and its variable type); a code the codebook doesn't list says so. Codebook "
        "records stay in the raw layer; no value is changed.",
        input_fields=input_fields,
        explain_input=explain_input,
    )
)
