"""mmwr_week_ending (hook staging): the Saturday that ends each published MMWR week, in the shared projection.

For a publisher that gives a week only as its MMWR year and week number (FluView's YEAR and WEEK). This is ADR 0016's
"parse a period header" for a period given in two fields: the raw layer keeps both as sent, and staging adds one
declared field, ``into``, holding the date (YYYY-MM-DD text, typed DATE by the contract) of the Saturday that ends
that week by CDC's MMWR week rule: every MMWR week runs Sunday to Saturday, and week 1 is the week that holds
4 January. It is the rule the reference model ``mmwr_calendar`` and ``stats.mmwr_week`` follow. The lake and the
live read never see the intermediate dbt models, so the weekly tools get a date only if staging makes it; this step
runs in the one shared projection so the lake, the live read and the dbt staging model give the same date.

Nothing is changed or dropped, and no date is guessed. The year is four digits with no leading zero (1000 to
9999); the week is a whole number, zero-padded or not, that the year has (1 to 52, or 53 in a 53-week year).
Anything else (week 0, week 53 of a 52-week year, "2026.0", an empty cell) leaves the field empty and keeps the
row. Declare ``into`` as a column that may be empty, and count rows with a year and week but no date as a warning
quality rule, so the answer says which weeks have no date (hard rule 2); declaring it required would hold back the
whole load for one odd row. Declared cardinality: one row in, one row out.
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
            f"read with {args.year_field if field == args.week_field else args.week_field} for the Saturday that "
            "ends its MMWR week (CDC's MMWR week rule), and kept as sent",
        )
    return None


def check_fields(args: Args, present: Iterable[str]) -> None:
    """Refuse a file this step would misread: one without the year or week field, or one that already has the
    field it adds or the names it works with."""
    have = set(present)
    missing = [f for f in input_fields(args) if f not in have]
    if missing:
        raise ExtensionLayoutRefused(
            f"the file no longer has the column{'s' if len(missing) > 1 else ''} {', '.join(missing)}; "
            "the publisher may have renamed it, so check the file and the catalog entry's year_field and week_field"
        )
    if args.into in have:
        raise ExtensionLayoutRefused(
            f"the file already has a field named {args.into}, which this step would add; "
            "give the step's into another name in the catalog entry"
        )
    working = sorted({_Y, _W} & have)
    if working:
        raise ExtensionLayoutRefused(
            f"the file already has {'fields' if len(working) > 1 else 'a field'} named {', '.join(working)}, "
            "which this step uses while it works; this extension can't read this file"
        )


def week_one(year_sql: str) -> str:
    """SQL for the Sunday that starts MMWR week 1 of a year: the Sunday on or before 4 January."""
    jan4 = f"make_date({year_sql}, 1, 4)"
    return f"({jan4} - CAST(dayofweek({jan4}) AS INTEGER))"


def staging(args: Args, relation: str, fields: Iterable[str]) -> StagingStep:
    fields = list(fields)
    check_fields(args, fields)
    y = (
        f"TRY_CAST(CASE WHEN regexp_full_match(trim({_q(args.year_field)}), '[1-9][0-9]{{3}}') "
        f"THEN trim({_q(args.year_field)}) END AS INTEGER)"
    )
    w = (
        f"TRY_CAST(CASE WHEN regexp_full_match(trim({_q(args.week_field)}), '[0-9]+') "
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
        summary="Adds the Saturday that ends each published MMWR week, given as its MMWR year and week number "
        "(CDC's MMWR week rule); no value is changed.",
        input_fields=input_fields,
        explain_input=explain_input,
    )
)
