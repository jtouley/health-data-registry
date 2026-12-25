"""field_parts (hook staging): the parts of one published field's text, each in a field of its own.

For a publisher that prints two facts in one cell, such as an interval "22, 49" whose two bounds a contract reads
as two columns. ``pattern`` (RE2, linear time) is matched against the whole of ``field``; each group is one field,
named by ``into`` in order, holding that part exactly as printed, nothing trimmed. It runs in the one shared
projection (lake, live read and dbt alike), and the field itself is handed on unchanged.

Nothing is guessed and no row is dropped: a value the pattern doesn't match whole (a blank, a missing code, any
other text) leaves every part empty, and so does a group that matched nothing. A part is a field staging made, so the
review queue of values staging couldn't use (staging.problem_select) never lists such a value: read the field itself
in the contract too, and count rows with a value there but no part as a warning quality rule that leaves out the
declared missing codes, so the answer says which values weren't split (hard rule 2). Declared cardinality: one row
in, one row out.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Final

from pydantic import Field, field_validator, model_validator

from health_data_registry.adapters.extensions import (
    Extension,
    ExtensionLayoutRefused,
    StagingStep,
    part_names,
    register,
)
from health_data_registry.source_config import Strict, match_whole, safe_pattern

_SOURCE: Final = r"^[^\"\x00-\x1f]{1,64}$"  # a field name generated SQL can quote
# The pattern is written into the generated dbt model, where Jinja would read these as its own, or end a line.
_UNSAFE: Final = r"(?s).*(\{\{|\{%|\{#|[\x00-\x1f]).*"


class Args(Strict):
    field: str = Field(pattern=_SOURCE)
    pattern: str
    into: list[str] = Field(min_length=1, max_length=9)

    @field_validator("into")
    @classmethod
    def _names(cls, v: list[str]) -> list[str]:
        return part_names("field_parts", v)

    @model_validator(mode="after")
    def _groups(self) -> Args:
        if match_whole(_UNSAFE, self.pattern) is not None:
            raise ValueError(
                "field_parts' pattern has '{{', '{%', '{#' or a control character; write it without"
            )
        if self.field.casefold() in self.into:
            raise ValueError("into names new fields; the field that is split keeps its own name and text")
        safe_pattern(self.pattern, groups=len(self.into))
        return self


def _q(ident: str) -> str:
    return '"' + ident.replace('"', '""') + '"'


def staging(args: Args, relation: str, fields: Iterable[str]) -> StagingStep:
    fields = list(fields)
    if args.field not in fields:
        raise ExtensionLayoutRefused(
            f"the file no longer has the column {args.field}; the publisher may have renamed it, so check the file "
            "and the catalog entry's field"
        )
    taken = sorted({f.casefold() for f in fields} & set(args.into))
    if taken:
        raise ExtensionLayoutRefused(
            f"the file already has a field named {', '.join(taken)}, which this step would add; "
            "give the step's into other names in the catalog entry"
        )
    src = _q(args.field)
    pattern = args.pattern.replace("'", "''")  # inside the quotes of the two literals below
    whole, anchored = f"'{pattern}'", f"'^(?:{pattern})$'"
    parts = [
        f"CASE WHEN regexp_full_match({src}, {whole}) THEN nullif(regexp_extract({src}, {anchored}, {i}), '') END "
        f"AS {_q(name)}"
        for i, name in enumerate(args.into, start=1)
    ]
    # Every name is quoted and every text is a doubled-quote literal; relation is the caller's own relation.
    sql = "(" + " ".join(["SELECT *,", ", ".join(parts), "FROM", relation]) + ")"
    return StagingStep(sql=sql, fields=(*fields, *args.into), rows_per_row=1)


def input_fields(args: Args) -> list[str]:
    return [args.field]


EXTENSION = register(
    Extension(
        name="field_parts",
        hook="staging",
        args_model=Args,
        run=staging,
        summary="The parts of one published field's text (an interval's two bounds), each exactly as printed; the "
        "field itself is kept.",
        input_fields=input_fields,
    )
)
