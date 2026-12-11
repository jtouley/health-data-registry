"""mmwr_week_ending (hook staging): the Saturday that ends a published MMWR year and week, in the shared projection.

For a publisher that gives a week only as its MMWR year and week number (FluView's YEAR and WEEK). The raw layer
keeps both as sent; staging adds one field, ``into``, holding the date (YYYY-MM-DD text, typed DATE by the
contract) of the Saturday that ends that week by CDC's MMWR week rule: every MMWR week runs Sunday to Saturday, and
week 1 is the week that holds 4 January. It is the rule the reference model ``mmwr_calendar`` and ``stats.mmwr_week``
follow, so the lake, the live read, the dbt staging model and the dbt calendar give the same date.

Nothing is changed or dropped, and no date is guessed: a year that isn't four digits, a week that isn't a whole
number, or a week the year doesn't have (week 53 of a 52-week year, week 0) leaves the field empty, and a contract
that declares the field required then stops the load. Declared cardinality: one row in, one row out.
"""

from __future__ import annotations

from collections.abc import Iterable

from pydantic import Field, model_validator

from health_data_registry.adapters.extensions import Extension, ExtensionLayoutRefused, StagingStep, register
from health_data_registry.source_config import Strict

_NAME = r"^[^\"\x00-\x1f]{1,64}$"  # a field name generated SQL can quote
# The step's own working columns, dropped before it hands its rows on.
_Y, _W = "_mmwr_week_ending_year", "_mmwr_week_ending_week"


class Args(Strict):
    year_field: str = Field(pattern=_NAME)
    week_field: str = Field(pattern=_NAME)
    into: str = Field(pattern=_NAME)

    @model_validator(mode="after")
    def _distinct(self) -> Args:
        if len({self.year_field, self.week_field, self.into}) != 3:
            raise ValueError("year_field, week_field and into are three different fields")
        return self


def _q(ident: str) -> str:
    return '"' + ident.replace('"', '""') + '"'


def input_fields(args: Args) -> list[str]:
    return [args.year_field, args.week_field]


def explain_input(args: Args, field: str) -> tuple[str, str] | None:
    """Each field it reads is kept as sent; the date lands in ``into``."""
    if field in (args.year_field, args.week_field):
        return (
            args.into,
            f"read with {args.year_field if field == args.week_field else args.week_field} to give {args.into}, "
            "the Saturday that ends the MMWR week (CDC's MMWR week rule); kept as sent",
        )
    return None


def week_one(year_sql: str) -> str:
    """SQL for the Sunday that starts MMWR week 1 of a year: the Sunday on or before 4 January."""
    jan4 = f"make_date({year_sql}, 1, 4)"
    return f"({jan4} - CAST(dayofweek({jan4}) AS INTEGER))"


def staging(args: Args, relation: str, fields: Iterable[str]) -> StagingStep:
    fields = list(fields)
    taken = sorted({args.into, _Y, _W} & set(fields))
    if taken:
        raise ExtensionLayoutRefused(
            f"the file already has a field named {', '.join(taken)}, which this step would overwrite"
        )
    y = (
        f"TRY_CAST(CASE WHEN regexp_full_match(trim({_q(args.year_field)}), '[0-9]{{4}}') "
        f"THEN trim({_q(args.year_field)}) END AS INTEGER)"
    )
    w = (
        f"TRY_CAST(CASE WHEN regexp_full_match(trim({_q(args.week_field)}), '[0-9]{{1,2}}') "
        f"THEN trim({_q(args.week_field)}) END AS INTEGER)"
    )
    first, following = week_one(_q(_Y)), week_one(f"{_q(_Y)} + 1")
    date = (
        f"CASE WHEN {_q(_Y)} IS NOT NULL AND {_q(_W)} BETWEEN 1 AND ({following} - {first}) // 7 "
        f"THEN strftime({first} + CAST(7 * ({_q(_W)} - 1) + 6 AS INTEGER), '%Y-%m-%d') END"
    )
    # Every name is quoted (_q) and the arguments' pattern refuses quotes and control characters; relation is the
    # caller's own relation, as for every staging step.
    inner = " ".join(["SELECT *,", y, "AS", _q(_Y) + ",", w, "AS", _q(_W), "FROM", relation])
    outer = [
        "SELECT * EXCLUDE (" + _q(_Y) + ", " + _q(_W) + "),",
        date,
        "AS",
        _q(args.into),
        "FROM",
        f"({inner})",
    ]
    sql = "(" + " ".join(outer) + ")"
    return StagingStep(sql=sql, fields=(*fields, args.into), rows_per_row=1)


EXTENSION = register(
    Extension(
        name="mmwr_week_ending",
        hook="staging",
        args_model=Args,
        run=staging,
        summary="Adds the Saturday that ends each published MMWR year and week (CDC's MMWR week rule); no value is "
        "changed.",
        input_fields=input_fields,
        explain_input=explain_input,
    )
)
