"""Staging extension ``label_columns``: columns that say what a printed label stands for, beside the label.

Some tables name the place, group and measure of a row only in words set around it: the table's title, the heading
above a block, the label the row is set in under. This step adds one column per fact, read from those words by the
patterns the catalog declares, and keeps every field the row had, as sent:

    args:
      columns:
        sex:
          - {when: {section: "Sex at birth", row_label: "(Male|Female)"}, from: row_label, then: "\\1"}
          - {then: "All"}

A column takes the first of its rules whose every ``when`` pattern (RE2) matches the whole of its field, an empty field
being the empty text. ``then`` is the text the row gets; ``\\1`` to ``\\9`` in it stand for the groups of the
pattern on the field ``from`` names. A row no rule matches has no value in that column (a contract that requires the
column then refuses the load, so a label nobody has read is never served under a guess). One row stays one row.

A rule may instead give ``percent_of``, a field holding a share of 1 (0.0042) whose page prints a percent: the
column is that field times 100 (0.42), beside the field, which is kept as sent. A value that isn't a number (empty,
a suppression mark) gives no value::

    args:
      columns:
        percent:
          - {percent_of: "SUM(Percent)"}
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Annotated

from pydantic import Field, StringConstraints, field_validator, model_validator

from health_data_registry.adapters.extensions import (
    Extension,
    ExtensionLayoutRefused,
    StagingStep,
    register,
)
from health_data_registry.source_config import Strict, compile_pattern, safe_pattern
from health_data_registry.sql_quoting import quote_ident as _q

_Name = Annotated[str, StringConstraints(pattern=r"^[A-Za-z_][A-Za-z0-9_ ]{0,62}$")]
# A publisher field a rule reads, as sent ("Measure Names (alias)"): any text generated SQL can quote and dbt won't
# read as its own.
_Field = Annotated[str, StringConstraints(pattern=r"^[^\"{}\x00-\x1f]{1,100}$")]
MAX_RULES = 200


class Rule(Strict):
    when: dict[_Field, str] = Field(default_factory=dict)
    source: _Field | None = Field(default=None, alias="from")
    then: str | None = Field(default=None, min_length=1, max_length=400)
    percent_of: _Field | None = None

    @field_validator("when")
    @classmethod
    def _patterns(cls, v: dict[str, str]) -> dict[str, str]:
        return {field: safe_pattern(p) for field, p in v.items()}

    @model_validator(mode="after")
    def _groups(self) -> Rule:
        if (self.then is None) == (self.percent_of is None):
            raise ValueError("a rule gives then or percent_of, one of the two")
        if self.then is None:
            if self.source is not None:
                raise ValueError("percent_of names its own field, so the rule takes no from")
            return self
        after = self.then.split("\\")[1:]
        if any(piece[:1] not in tuple("123456789") for piece in after):
            raise ValueError("a rule's then holds plain text and \\1 to \\9, no other backslash")
        asked = {int(piece[0]) for piece in after}
        if bool(asked) != (self.source is not None):
            raise ValueError("a rule names from exactly when its then uses a group (\\1)")
        if self.source is not None:
            if self.source not in self.when:
                raise ValueError(f"a rule's from ({self.source}) is one of the fields its when matches")
            if max(asked) > compile_pattern(self.when[self.source]).groups:
                raise ValueError(f"a rule's then asks for a group its pattern on {self.source} doesn't have")
        return self


class Args(Strict):
    columns: dict[_Name, list[Rule]] = Field(min_length=1)

    @model_validator(mode="after")
    def _consistent(self) -> Args:
        if sum(map(len, self.columns.values())) > MAX_RULES:
            raise ValueError(f"label_columns takes at most {MAX_RULES} rules")
        for name, rules in self.columns.items():
            if not rules:
                raise ValueError(f"{name} has no rule")
            if any(not r.when for r in rules[:-1]):
                raise ValueError(f"{name}: only its last rule may match every row (no when)")
        made = set(self.columns) & set(input_fields(self))
        if made:
            raise ValueError(f"{', '.join(sorted(made))} is both a field a rule reads and a column it makes")
        if not input_fields(self):
            raise ValueError("label_columns reads at least one field")
        return self


def lit(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def input_fields(args: Args) -> list[str]:
    return sorted(
        {
            f
            for rules in args.columns.values()
            for r in rules
            for f in (*r.when, *filter(None, [r.percent_of]))
        }
    )


def explain_input(args: Args, field: str) -> tuple[str, str] | None:
    """Every field is kept as sent; the first column it helps to name says so."""
    for name, rules in args.columns.items():
        if any(field == r.percent_of for r in rules):
            return name, "also read times 100, the percent the page prints, and kept as sent"
        if any(field in r.when for r in rules):
            return name, "read for what the row's labels stand for, and kept as sent"
    return None


def matches(column: str, pattern: str) -> str:
    """SQL: whether the whole of a column's text (an empty value being the empty text) matches the RE2 pattern."""
    return f"regexp_matches(coalesce({column}, ''), {lit(_whole(pattern))})"


def _whole(pattern: str) -> str:
    return f"^(?:{pattern})$"


def _rule_sql(rule: Rule) -> tuple[str, str]:
    tests = [matches(_q(f), p) for f, p in rule.when.items()]
    if rule.percent_of is not None:
        # 10 places: enough for any share, few enough that 0.0042 reads 0.42.
        value = f"CAST(round(TRY_CAST({_q(rule.percent_of)} AS DOUBLE) * 100, 10) AS VARCHAR)"
        return " AND ".join(tests), value
    if rule.source is None:
        return " AND ".join(tests), lit(str(rule.then))
    text, *groups = str(rule.then).split("\\")  # each piece after the first starts with its group's number
    parts = [lit(text)] if text else []
    pattern = lit(_whole(rule.when[rule.source]))
    for piece in groups:
        parts.append(f"regexp_extract(coalesce({_q(rule.source)}, ''), {pattern}, {piece[0]})")
        if piece[1:]:
            parts.append(lit(piece[1:]))
    return " AND ".join(tests), " || ".join(parts)


def _column_sql(rules: list[Rule]) -> str:
    cases = [_rule_sql(r) for r in rules]
    if not cases[-1][0]:
        if len(cases) == 1:
            return cases[0][1]
        *cases, (_always, otherwise) = cases
    else:
        otherwise = "NULL"
    whens = " ".join(f"WHEN {test} THEN {value}" for test, value in cases)
    return f"CASE {whens} ELSE {otherwise} END"


def staging(args: Args, relation: str, fields: Iterable[str]) -> StagingStep:
    fields = list(fields)
    have = set(fields)
    # A reader's suppression flag ("<field> flag") is on a load only where a mark was shown: never a layout change.
    # The load's relation holds every field the source reads, so an absent one reads as empty.
    missing = [f for f in input_fields(args) if f not in have and not f.endswith(" flag")]
    if missing:
        raise ExtensionLayoutRefused(f"the table no longer has the fields {', '.join(missing)}")
    clash = sorted(set(args.columns) & have)
    if clash:
        raise ExtensionLayoutRefused(f"the table already has a field named {', '.join(clash)}")
    # Every name is quoted (_q) and every pattern and text a quoted literal (lit); joined, not formatted.
    made = ", ".join(f"{_column_sql(rules)} AS {_q(name)}" for name, rules in args.columns.items())
    return StagingStep(
        sql="".join(["(SELECT *, ", made, " FROM ", relation, ")"]),
        fields=(*fields, *args.columns),
        rows_per_row=1,
    )


EXTENSION = register(
    Extension(
        name="label_columns",
        hook="staging",
        args_model=Args,
        run=staging,
        summary="Adds columns that say what a row's printed labels stand for (its place, group and measure), by "
        "declared patterns; every printed field is kept as sent.",
        input_fields=input_fields,
        explain_input=explain_input,
    )
)
