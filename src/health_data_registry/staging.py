"""Contract-driven staging: the one typed projection from raw publisher records, read only from the contract.

The layers follow sources -> staging -> intermediate -> marts (the dbt project in transform/):

    raw           the publisher's bytes, kept by sha256 (store.write_raw); an adapter only fetches and parses them
                  into records keyed by the publisher's own field names, every value as published text
    staging       this module: rename, type, blank the codebook's missing codes. Nothing per source but
                  declared extensions. The dbt
                  staging models are generated from the same projection (transform_gen.py), so the lake, the
                  live in-memory table and dbt type every column the same way; a source's declared
                  `staging` extensions (stage_entry) run inside the same projection
    intermediate  business rules (total rows, renamed labels, partial places, conformed keys), in dbt
    marts         dimensions and one fact per source, in dbt; metrics read them

What staging applies, and the contract property each comes from:

    column names          schema.properties[].name, read from customProperties.sourceField
    types                 physicalType, which must agree with logicalType (registry.LOGICAL_TYPES)
    numbers               every numeric column accepts only a plain decimal number (PLAIN_NUMBER), after digit
                          grouping and the percent sign: 'nan', 'inf', '1_000' or a number too large to hold is
                          left empty and flagged; a count with a fraction likewise, never made a different
                          count (one written with an exponent is read at DOUBLE precision)
    missing-value codes   customProperties.missingCodes become NULL (never on a flag column: hard rule 4)
    required columns      required: true; an empty value is flagged, on the lake and the live path alike
                          (the row is kept, and hard rule 1 forbids a guess)
    declared fields       every customProperties.sourceField must appear in a full load, unless the contract
                          marks the column mayBeEmpty; a renamed or dropped publisher field is flagged, so
                          an all-empty column is never silent
    code lists            a flag column's enum or customProperties.flagCodes; a code the contract doesn't list is
                          kept as published and reported, so every answer from the table says so
    inline codes          customProperties.inlineCodes on a flag column reading the same publisher field as its
                          number (HepTracker writes 'S' or '—' where a count would be): the flag keeps the trimmed
                          text wherever the number came out empty, so a new code is kept and reported like any
                          unlisted flag code instead of stopping the load (hard rules 1 and 4)
    digit grouping        customProperties.thousandsSeparator: "1,234" reads as 1234, and only a value written as
                          whole groups of three digits loses its separators
    percent sign          customProperties.percentSign on a DOUBLE column: "12.5%" reads as 12.5, and only a number
                          with the sign after it loses it
    date layout           customProperties.dateFormat on a DATE or TIMESTAMP column: the publisher's own layout
                          (CMS writes 12/31/2025) as a strptime format; without it, ISO dates only

The column descriptions and code lists travel with the table as DuckDB comments and as Parquet key-value
metadata (SILVER_METADATA_KEY), so the hub copy carries them too.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, field, replace
from typing import Any

import duckdb

from health_data_registry.quality import QualityReport, Rule, rules_for, run_rules
from health_data_registry.registry import CatalogEntry, Column, Contract
from health_data_registry.sql_quoting import quote_ident as _q

SILVER_METADATA_KEY = "health_data_registry.silver"
SILVER_LAYOUT_VERSION = "1"


class ContractLayoutRefused(ValueError):
    """A source's staging step can't read the load (its codebook, its row count, a record of no known kind). The
    saved files stay; the fix is to the catalog or contract, then a parse. A value or a field the contract doesn't
    fit refuses nothing: it is flagged (StagingReport.problems)."""


@dataclass(frozen=True)
class SilverColumn:
    """One typed column, every field read from the contract."""

    name: str
    physical_type: str
    logical_type: str
    description: str
    source_field: str
    unit: str | None = None
    codes: tuple[str, ...] = ()
    missing_codes: tuple[str, ...] = ()


@dataclass(frozen=True)
class StagingReport:
    """What one staging run found: its rows, codes the contract doesn't list (column -> codes), the values it
    couldn't use (column, reason, rows: each row kept, that cell empty) and the fields that never appeared."""

    row_count: int
    unlisted_codes: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    problems: tuple[tuple[str, str, int], ...] = ()
    absent: tuple[str, ...] = ()
    person_level: str = (
        ""  # why the row guard reads what staging made as one row per person, when a load is stored
    )

    def notes(self) -> list[str]:
        """Plain-words notes for every answer from this table: a code outside the contract is a data problem."""
        missing = [
            f"The publisher's records no longer have the field {name!r}, which the registry reads, so what it "
            "filled is empty here; the publisher may have renamed it."
            for name in self.absent
        ]
        unread = [
            f"{rows:,} row(s) have no usable value in {col} ({reason}); they are kept with that cell empty."
            for col, reason, rows in self.problems
        ]
        codes_outside = [
            f"The publisher's {col} column holds the code{'s' if len(codes) > 1 else ''} "
            f"{', '.join(repr(c) for c in codes)}, which the reviewed contract doesn't list, so what "
            f"{'they mean' if len(codes) > 1 else 'it means'} is not known here."
            for col, codes in sorted(self.unlisted_codes.items())
        ]
        return [*missing, *unread, *codes_outside]

    def as_dict(self) -> dict[str, Any]:
        return {
            "layout_version": SILVER_LAYOUT_VERSION,
            "row_count": self.row_count,
            "unlisted_codes": {k: list(v) for k, v in sorted(self.unlisted_codes.items())},
            **({"problems": [list(p) for p in self.problems]} if self.problems else {}),
            **({"absent": list(self.absent)} if self.absent else {}),
        }


def _lit(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _mark_meaning(mark: str, why: str) -> str:
    return "'" + mark + "' = " + why + " (the publisher's footnote)"


def period_mark_sql(column: Column, expr: str) -> str:
    """SQL for what a marked period's mark means, from the contract's periodMarks: "'*' = <the publisher's
    footnote>" when the period ends with a declared mark, else NULL. The period itself is never changed."""
    whens = " ".join(
        f"WHEN ends_with(CAST({expr} AS VARCHAR), {_lit(m)}) AND CAST({expr} AS VARCHAR) <> {_lit(m)} "
        f"THEN {_lit(_mark_meaning(m, why))}"
        for m, why in column.period_marks
    )
    return f"CASE {whens} END" if whens else "NULL"


def silver_schema(contract: Contract) -> tuple[SilverColumn, ...]:
    """The typed table's columns, in contract order."""
    return tuple(
        SilverColumn(
            name=c.name,
            physical_type=c.physical_type,
            logical_type=c.logical_type,
            description=c.description,
            source_field=c.source_field,
            unit=c.unit,
            codes=tuple(code for code, _meaning in (*c.flag_codes, *c.code_list)),
            missing_codes=c.missing_codes,
        )
        for c in contract.columns
    )


_NUMERIC = ("BIGINT", "INTEGER", "DOUBLE")


def inline_flag(contract: Contract, column: Column) -> Column | None:
    """The flag column that keeps the codes written in place of this numeric column's number (customProperties
    inlineCodes on a flag reading the same publisher field), if the contract declares one."""
    if column.physical_type not in _NUMERIC:
        return None
    return next((f for f in contract.columns if f.inline_codes and f.flag_for == column.name), None)


def inline_number(contract: Contract, flag: Column) -> Column | None:
    """The numeric column whose publisher field this flag column shares, when it keeps inline codes."""
    if not flag.inline_codes:
        return None
    number = next((n for n in contract.columns if n.name == flag.flag_for), None)
    return number if number is not None and inline_flag(contract, number) is flag else None


# A number as a publisher writes one, once digit grouping is gone: DuckDB's own casts also read 'nan', 'inf',
# 'Infinity' and '1_000', which no publisher means as a number, so a numeric column accepts only this.
PLAIN_NUMBER = r"\s*[-+]?(\d+(\.\d*)?|\.\d+)([eE][-+]?\d+)?\s*"
# Of those, the ones without an exponent that are whole as written, and the ones with an exponent.
_WHOLE = r"\s*[-+]?(\d+(\.0*)?|\.0+)\s*"
_EXPONENT = r"\s*[-+]?(\d+(\.\d*)?|\.\d+)[eE][-+]?\d+\s*"


def grouped_pattern(sep: str) -> str:
    """The regular expression (RE2 and Python alike) for a number written as whole groups of three digits."""
    return rf"\s*-?\d{{1,3}}({re.escape(sep)}\d{{3}})+(\.\d+)?\s*"


def ungroup(value: str, sep: str | None) -> str:
    """`value` with its digit-group separators removed, only when it is written as whole groups of three: the
    same rule as ungrouped_sql, for checks that read the publisher's text outside DuckDB."""
    if sep is None or not re.fullmatch(grouped_pattern(sep), value):
        return value
    return value.replace(sep, "")


def ungrouped_sql(text: str, sep: str | None) -> str:
    """SQL for `text` with its digit-group separators removed, only when it is written as whole groups of three."""
    if sep is None:
        return text
    pattern = _lit(grouped_pattern(sep))
    return f"CASE WHEN regexp_full_match({text}, {pattern}) THEN replace({text}, {_lit(sep)}, '') ELSE {text} END"


def without_percent_sql(text: str, percent_sign: bool) -> str:
    """SQL for `text` without the percent sign printed after a number ('12.5%'), for a column that declares one."""
    if not percent_sign:
        return text
    number = _lit(PLAIN_NUMBER + r"%\s*")
    return f"CASE WHEN regexp_full_match({text}, {number}) THEN replace({text}, '%', '') ELSE {text} END"


# What a column of each type expects, in the words an answer uses (hard rule 12).
_EXPECTED = {
    "BIGINT": "a whole number",
    "INTEGER": "a whole number",
    "DOUBLE": "a number",
    "DATE": "a date",
    "TIMESTAMP": "a date and time",
    "BOOLEAN": "true or false",
}


def _number_sql(src: str, physical_type: str) -> str:
    """SQL for a numeric column's value: empty unless `src` is a plain number its type can hold."""
    text = f"trim({src})"
    if physical_type == "DOUBLE":
        plain = f"CASE WHEN regexp_full_match({text}, {_lit(PLAIN_NUMBER)}) THEN {text} END"
        # A plain number too large for a DOUBLE ('1e400') casts to infinity, which nobody sent.
        return f"nullif(nullif(TRY_CAST({plain} AS DOUBLE), 'inf'), '-inf')"
    # A whole number is read from its own digits, since a cast would round a fraction away. One written with an
    # exponent is read as a DOUBLE: past 2^53 whoever wrote it that way had already rounded it.
    double = f"TRY_CAST({text} AS DOUBLE)"
    return (
        f"CASE WHEN regexp_full_match({text}, {_lit(_WHOLE)}) THEN TRY_CAST({text} AS {physical_type}) "
        f"WHEN regexp_full_match({text}, {_lit(_EXPONENT)}) THEN "
        f"CASE WHEN {double} = trunc({double}) THEN TRY_CAST({double} AS {physical_type}) END END"
    )


def _typed(contract: Contract, c: Column) -> str:
    """SQL for one column's typed value, read from its publisher field."""
    src = _q(c.source_field)
    if c.missing_codes:
        codes = ", ".join(_lit(m) for m in c.missing_codes)
        src = f"CASE WHEN trim({src}) IN ({codes}) THEN NULL ELSE {src} END"
    if c.physical_type in _NUMERIC:
        src = without_percent_sql(ungrouped_sql(src, c.thousands_separator), c.percent_sign)
    # TRY_CAST everywhere: a value that isn't the contract's type leaves the cell empty and is flagged
    # (problem_select), never stops the load.
    if c.physical_type == "BOOLEAN":
        return f"CASE lower(trim({src})) WHEN 'true' THEN true WHEN 'false' THEN false ELSE NULL END"
    if c.physical_type == "VARCHAR":
        # A required text value that is blank is no value: empty and flagged, never a blank key. Others are as sent.
        return f"CASE WHEN trim({src}) <> '' THEN {src} END" if c.required else src
    if c.physical_type in ("DATE", "TIMESTAMP") and c.date_format:
        # The publisher's own date layout (customProperties.dateFormat), e.g. CMS's 12/31/2025.
        return f"TRY_CAST(try_strptime(NULLIF(trim({src}), ''), {_lit(c.date_format)}) AS {c.physical_type})"
    if c.physical_type in ("DATE", "TIMESTAMP"):
        # Socrata floating timestamps look like 2024-01-06T00:00:00.000
        return f"TRY_CAST(TRY_CAST(NULLIF(trim({src}), '') AS TIMESTAMP) AS {c.physical_type})"
    if c.physical_type in _NUMERIC:
        return _number_sql(src, c.physical_type)
    return f"TRY_CAST(NULLIF(trim({src}), '') AS {c.physical_type})"


def typed_select(contract: Contract) -> str:
    """The contract-driven projection from raw publisher fields (all read as text) to typed columns."""
    parts = []
    for c in contract.columns:
        number = inline_number(contract, c)
        if number is not None:
            # Inline codes: the publisher's text, trimmed, wherever the number column came out empty, so the two
            # columns split the field by construction and no published text is lost from both.
            src = _q(c.source_field)
            expr = f"CASE WHEN nullif(trim({src}), '') IS NOT NULL AND ({_typed(contract, number)}) IS NULL THEN trim({src}) END"
        else:
            expr = _typed(contract, c)
        parts.append(f"{expr} AS {_q(c.name)}")
    return ",\n  ".join(parts)


def problem_select(contract: Contract, relation: str) -> str | None:
    """One row per value staging couldn't use in ``relation``: (column_name, reason, value_as_sent). The review
    queue: the load counts it, and dbt runs it as a warning test. One scan whatever the number of columns. None
    when no column of the contract could have one. Every name in it is quoted and comes from the contract (never
    from a publisher's data); ``relation`` is the caller's, and each condition is this module's own projection."""
    cases = []
    for c in contract.columns:
        for reason, where in _problem(contract, c):
            sent = f"CAST({_q(c.source_field)} AS VARCHAR)"
            found = f"column_name := {_lit(c.name)}, reason := {_lit(reason)}, value_as_sent := {sent}"
            cases.append(f"CASE WHEN {where} THEN struct_pack({found}) END")
    if not cases:
        return None
    listed = ",\n    ".join(cases)
    head = "SELECT unusable.* FROM (\n  SELECT unnest([\n    "
    return head + listed + "\n  ]) AS unusable FROM " + relation + "\n) WHERE unusable IS NOT NULL"


def _problem(contract: Contract, c: Column) -> list[tuple[str, str]]:
    """The one way a column's value can be unusable, as (reason, condition over the raw relation), if any."""
    if inline_number(contract, c) is not None:
        return []  # its number column's text, split by construction
    empty = f"({_typed(contract, c)}) IS NULL"
    if c.required:
        return [("a value is always expected here, and the publisher sent none that can be read", empty)]
    if c.physical_type == "VARCHAR" or inline_flag(contract, c) is not None:
        return []
    src = _q(c.source_field)
    codes = "".join(f", {_lit(m)}" for m in c.missing_codes)
    said = (
        f"the publisher sent something here that isn't {_EXPECTED.get(c.physical_type, 'a readable value')}"
    )
    return [(said, f"{empty} AND trim({src}) NOT IN (''{codes})")]


def _problems(
    con: duckdb.DuckDBPyConnection, contract: Contract, source: str
) -> tuple[tuple[str, str, int], ...]:
    """Count the review queue of one staging run. The rows themselves aren't stored: dbt's <id>_values_are_read
    test lists them, and the raw layer holds every value as sent."""
    select = problem_select(contract, source)
    if select is None:
        return ()
    counted = ["SELECT column_name, reason, count(*) FROM (", select, ") GROUP BY ALL ORDER BY ALL"]
    found = con.execute(" ".join(counted)).fetchall()
    return tuple((str(c), str(r), int(n)) for c, r, n in found)


def absent_fields(contract: Contract, present: set[str]) -> list[str]:
    """Declared publisher fields that never appear in a load, leaving out columns the contract marks mayBeEmpty."""
    return sorted({c.source_field for c in contract.columns if not c.may_be_empty} - present)


def stage(
    con: duckdb.DuckDBPyConnection,
    contract: Contract,
    source: str,
    *,
    table: str,
    temp: bool = False,
    present: set[str] | None = None,
) -> StagingReport:
    """Build the typed table `table` from `source` (a relation of text fields) with the contract's typed projection,
    and check it against the contract. The projection is always the contract's (typed_select): no caller can hand
    in other SQL. The live read's compiled dbt staging model goes through stage_compiled instead.

    `present` is every field name seen in the load's records, when the caller knows them: a declared field that
    never appears is reported (StagingReport.absent). A value that can't be read as its type, or an empty required
    one, leaves the row in with that cell empty and is reported (problems). A flag code the contract doesn't list is
    kept as published and reported. Nothing here refuses.
    """
    kind = "TEMP TABLE" if temp else "TABLE"

    def build() -> None:
        con.execute(f"CREATE {kind} {_q(table)} AS SELECT\n  {typed_select(contract)}\nFROM {source}")  # noqa: S608 - quoted contract identifiers

    return _checked(con, contract, source, build, table=table, temp=temp, present=present)


def _checked(
    con: duckdb.DuckDBPyConnection,
    contract: Contract,
    source: str,
    build: Callable[[], None],
    *,
    table: str,
    temp: bool,
    present: set[str] | None,
) -> StagingReport:
    """The staging checks every entry point shares: `build` creates `table` from `source`, then the review queue,
    the absent fields, the unlisted codes and the row count are reported."""
    absent = () if present is None else tuple(absent_fields(contract, present))
    build()
    problems = _problems(con, contract, source)
    unlisted: dict[str, tuple[str, ...]] = {}
    for c in contract.columns:
        if not c.flag_codes:
            continue
        listed = ", ".join(_lit(code) for code, _m in c.flag_codes)
        rows = con.execute(
            f"SELECT DISTINCT {_q(c.name)} FROM {_q(table)} WHERE nullif(trim({_q(c.name)}), '') IS NOT NULL "  # noqa: S608 - quoted contract identifiers
            f"AND {_q(c.name)} NOT IN ({listed}) ORDER BY 1"
        ).fetchall()
        if rows:
            unlisted[c.name] = tuple(str(r[0]) for r in rows)
    row = con.execute(f"SELECT count(*) FROM {_q(table)}").fetchone()  # noqa: S608 - quoted identifier
    if not temp:
        _comment(con, contract, table)
    return StagingReport(
        row_count=int(row[0]) if row else 0, unlisted_codes=unlisted, problems=problems, absent=absent
    )


@dataclass(frozen=True)
class Staged:
    """One staging run and the contract's quality rules run on its result."""

    staging: StagingReport
    quality: QualityReport

    def notes(self) -> list[str]:
        """Every plain-words note for answers from this table: unlisted codes, then data-check failures."""
        return [*self.staging.notes(), *self.quality.caveats()]


def stage_checked(
    con: duckdb.DuckDBPyConnection,
    contract: Contract,
    source: str,
    *,
    table: str,
    temp: bool = False,
    present: set[str] | None = None,
    entry: CatalogEntry | None = None,
) -> Staged:
    """Stage `source` into `table` (stage's checks, `present` included; with `entry`, after its staging
    extensions, as stage_entry), then run every quality rule of the contract on it: the live path. Lake snapshots
    are checked read-only after the file is closed (check_snapshot)."""
    if entry is None:
        report = stage(con, contract, source, table=table, temp=temp, present=present)
    else:
        report = stage_entry(con, entry, contract, source, table=table, temp=temp, present=present)

    return Staged(report, check_rules(con, contract, table))


def check_rules(con: duckdb.DuckDBPyConnection, contract: Contract, table: str) -> QualityReport:
    """Every quality rule of the contract on `table`: the one place the live paths run them."""
    return run_rules(con, table, rules_for(contract))


def check_snapshot(path: str, contract: Contract, table: str, more: Sequence[Rule] = ()) -> QualityReport:
    """Run the contract's quality rules, and ``more``, on a closed snapshot file, opened read-only and locked down.

    Rule SQL comes from a contract, which may be model-drafted (hard rule 3): besides the guard that checked it
    at load time, the file it runs on can't be written, and the connection can't reach files or the network.
    """
    from health_data_registry.sql_guard import harden

    con = duckdb.connect(path, read_only=True)
    try:
        harden(con)
        return run_rules(con, table, (*rules_for(contract), *more))
    finally:
        con.close()


def _comment(con: duckdb.DuckDBPyConnection, contract: Contract, table: str) -> None:
    """Carry the contract's descriptions into the DuckDB file, where tools and people can read them."""
    schema = (contract.raw.get("schema") or [{}])[0]
    desc = str(schema.get("description") or "").strip()
    if desc:
        con.execute(f"COMMENT ON TABLE {_q(table)} IS {_lit(desc)}")
    for c in contract.columns:
        con.execute(f"COMMENT ON COLUMN {_q(table)}.{_q(c.name)} IS {_lit(c.description)}")


def silver_metadata(contract: Contract) -> str:
    """The typed layout as JSON, written into the Parquet file so a hub copy carries its contract facts."""
    return json.dumps(
        {
            "layout_version": SILVER_LAYOUT_VERSION,
            "contract_id": contract.id,
            "contract_version": contract.version,
            "columns": [asdict(c) for c in silver_schema(contract)],
        },
        sort_keys=True,
    )


def write_parquet(con: duckdb.DuckDBPyConnection, contract: Contract, table: str, path: str) -> None:
    con.execute(
        f"COPY {_q(table)} TO {_lit(path)} (FORMAT parquet, KV_METADATA {{{_lit(SILVER_METADATA_KEY)}: "
        f"{_lit(silver_metadata(contract))}}})"
    )


# ------------------------------------------------------------------------------------------ staging extensions
# A source may name `staging` extensions (adapters.extensions): SQL steps over the raw relation, such as a pivot of
# a wide file. They run here, inside the one shared projection, so the lake, the live in-memory table and the
# generated dbt staging model apply the same SQL to the same raw records; only declared extensions, nothing else
# per source. Each step declares its cardinality, checked at the raw-to-staging boundary.


def _steps(entry: CatalogEntry) -> list[tuple[Any, Any]]:
    from health_data_registry.adapters.extensions import resolved

    return resolved(entry.source.extensions, "staging")


def raw_fields(entry: CatalogEntry, contract_fields: Sequence[str]) -> list[str]:
    """The raw fields a load hands on: the contract's source fields, except those a staging extension makes,
    plus the fields each extension reads."""
    steps = _steps(entry)
    if not steps:
        return list(contract_fields)
    produced: set[str] = set()
    inputs: set[str] = set()
    for ext, args in steps:
        ins = list(ext.input_fields(args))
        produced |= set(ext.run(args, "raw", ins).fields) - set(ins)
        inputs |= set(ins)
    return sorted(inputs | (set(contract_fields) - produced))


def _raw_split(entry: CatalogEntry) -> tuple[str, str | None] | None:
    """The first staging step's predicates over the raw relation: the rows it stages and the rows it keeps in the raw
    layer. Only the first step reads the raw relation, so only it may pick rows; a later step that does is refused,
    never ignored."""
    found = [
        (i, where, step.raw_rows_set_aside)
        for i, (ext, args) in enumerate(_steps(entry))
        if (where := (step := ext.run(args, "raw", list(ext.input_fields(args)))).raw_rows_where)
    ]
    if not found:
        return None
    if len(found) > 1 or found[0][0] != 0:
        raise ValueError(
            f"{entry.id}: only the first staging step reads the raw records, so only it may pick which of them are "
            "staged; put the step that picks them first, and only one such step"
        )
    return found[0][1], found[0][2]


def raw_rows_where(entry: CatalogEntry) -> str | None:
    """The predicate over the raw relation that picks the rows the source's staging step stages, when its load holds
    records of more than one kind (codebook_decode's data rows beside their codebook); None: every raw row."""
    split = _raw_split(entry)
    return split[0] if split else None


def staged_source(
    entry: CatalogEntry, relation: str, present: set[str] | None
) -> tuple[str, set[str] | None, int | None]:
    """The relation after the source's staging extensions, the fields it then has (None when not known), and how
    many staged rows one raw row makes (None: a step counts them from the load, expected_rows).

    With ``present`` None (the generated dbt model, a ``--max-rows`` sample) each step is given only the fields
    it declares it reads, so its layout check can't see a missing or extra column: the full load already refused
    such a file before LATEST moved, and dbt reads only what LATEST names. ``made_fields`` gives the fields the
    steps make in either case, for the row guard.
    """
    sql, fields = relation, present
    rows_per_row: int | None = 1
    steps = _steps(entry)
    for ext, args in steps:
        step = ext.run(args, sql, sorted(fields) if fields is not None else list(ext.input_fields(args)))
        if step.rows_per_row is None and len(steps) > 1:
            raise ValueError(f"{entry.id}: {ext.name} counts its own rows, so it is the only staging step")
        sql = step.sql
        rows_per_row = None if step.rows_per_row is None else (rows_per_row or 1) * step.rows_per_row
        fields = set(step.fields) if fields is not None else None
    return sql, fields, rows_per_row


def expected_rows_sql(entry: CatalogEntry, relation: str) -> str:
    """The query a self-counting staging step (rows_per_row None) gives for the number of rows it must make."""
    ext, args = _steps(entry)[0]
    return str(ext.run(args, relation, list(ext.input_fields(args))).expected_rows)


def staging_steps_sha256(entry: CatalogEntry) -> str:
    """The sha256 of the SQL the source's staging extensions make of a relation: what its catalog entry's steps and
    their arguments add to the compiled staging model, recorded with it (live.models_for)."""
    sql, _fields, _rows = staged_source(entry, "raw", None)
    return hashlib.sha256(sql.encode()).hexdigest()


def made_fields(entry: CatalogEntry) -> set[str]:
    """The fields the source's staging steps make from the fields they declare they read: known without a load,
    so the row guard on what an extension makes runs on every load, a partial sample included."""
    fields: set[str] = set()
    for ext, args in _steps(entry):
        ins = list(ext.input_fields(args))
        fields = (fields - set(ins)) | set(ext.run(args, "raw", sorted(fields | set(ins))).fields)
    return fields


def _refuse_unpicked_raw_rows(
    con: duckdb.DuckDBPyConnection,
    contract: Contract,
    source: str,
    split: tuple[str, str | None],
) -> str:
    """The relation of rows the first staging step stages. Every other raw record (another kind, or none) refuses
    the load: it is neither a data row nor a record the step keeps in the raw layer."""
    # Predicates a registered extension built from validated arguments.
    stages, aside = split
    other = f"NOT coalesce(({stages}), false)" + (f" AND NOT coalesce(({aside}), false)" if aside else "")
    row = con.execute(" ".join(["SELECT count(*) FROM", source, "WHERE", other])).fetchone()
    if row and row[0]:
        raise ContractLayoutRefused(
            f"{contract.id}: {row[0]} raw record{'s are' if row[0] != 1 else ' is'} neither a data row nor a "
            "record the staging step keeps in the raw layer (another kind, or none); nothing was kept"
        )
    return " ".join(["(SELECT * FROM", source, "WHERE", stages, ")"])


def _stage_refusing_codebook(
    con: duckdb.DuckDBPyConnection, contract: Contract, build: Callable[[], StagingReport], *, table: str
) -> StagingReport:
    """``build``, turning codebook_decode's DuckDB error into a layout refusal and dropping the table it was
    building."""
    try:
        return build()
    except duckdb.InvalidInputException as e:
        said = next((p for p in ("codebook_decode: ", "weekly_table_rows: ") if p in str(e)), None)
        if said is None:
            raise
        con.execute(f"DROP TABLE IF EXISTS {_q(table)}")
        raise ContractLayoutRefused(f"{contract.id}: {str(e).split(said, 1)[1]}") from e


def _refuse_wrong_cardinality(
    con: duckdb.DuckDBPyConnection,
    contract: Contract,
    table: str,
    *,
    row_count: int,
    raw_rows: int,
    rows_per_row: int | None,
    data_only: bool,
    expected: str | None = None,
) -> None:
    """Refuse a load whose staged row count is not raw rows times the steps' declared rows_per_row, or, where a step
    counts its own (``expected``, its query), the number that query gives."""
    if rows_per_row is None:
        found = con.execute(str(expected)).fetchone()
        wanted = int(found[0] or 0) if found else 0
    else:
        wanted = raw_rows * rows_per_row
    if row_count != wanted:
        con.execute(f"DROP TABLE IF EXISTS {_q(table)}")
        raise ContractLayoutRefused(
            f"{contract.id}: staging made {row_count} rows from {raw_rows}{' data' if data_only else ''}, not the "
            f"{wanted} "
            "its declared steps make; nothing was kept"
        )


def stage_entry(
    con: duckdb.DuckDBPyConnection,
    entry: CatalogEntry,
    contract: Contract,
    source: str,
    *,
    flag_person_level: bool = False,
    table: str,
    temp: bool = False,
    present: set[str] | None = None,
) -> StagingReport:
    """``stage`` after the entry's staging extensions, with the row guard on what they make and their declared
    cardinality checked (staged rows = raw rows x rows_per_row), so a step that drops or repeats rows is refused.
    With ``flag_person_level`` (a load being stored) the guard's finding comes back on the report, not as a
    refusal."""

    def run(relation: str, fields: set[str] | None) -> StagingReport:
        return stage(con, contract, relation, table=table, temp=temp, present=fields)

    return _after_steps(
        con, entry, contract, source, run, table=table, present=present, flag_person_level=flag_person_level
    )


def stage_compiled(
    con: duckdb.DuckDBPyConnection,
    entry: CatalogEntry,
    contract: Contract,
    source: str,
    compiled: str,
    *,
    table: str,
    temp: bool = False,
    present: set[str] | None = None,
) -> StagingReport:
    """The live read's staging: `compiled` is the source's generated dbt staging model (live_models.yml), which is
    the contract's projection over `source`, extensions applied, with each row's provenance beside it. Its only
    caller is live.run_models, with SQL whose recorded contract texts and staging steps live.models_for has checked
    against the installed ones (tests/test_staging_compiled.py keeps it so); the SQL text itself is not compared. Every check stage_entry runs, runs here on its result all the same."""
    kind = "TEMP TABLE" if temp else "TABLE"

    def build() -> None:
        con.execute(f"CREATE {kind} {_q(table)} AS {compiled}")

    def run(relation: str, fields: set[str] | None) -> StagingReport:
        return _checked(con, contract, relation, build, table=table, temp=temp, present=fields)

    return _after_steps(
        con, entry, contract, source, run, table=table, present=present, flag_person_level=False
    )


def _after_steps(
    con: duckdb.DuckDBPyConnection,
    entry: CatalogEntry,
    contract: Contract,
    source: str,
    run: Callable[[str, set[str] | None], StagingReport],
    *,
    table: str,
    present: set[str] | None,
    flag_person_level: bool,
) -> StagingReport:
    """`run` on the relation the entry's staging extensions make of `source` (on `source` itself when it has none),
    with the row guard and the steps' declared cardinality around it."""
    from health_data_registry.adapters import PiiTags, check_tagged
    from health_data_registry.adapters.extensions import ExtensionRefused
    from health_data_registry.adapters.row_guard import RowLevelRefused

    if not _steps(entry):
        return run(source, present)
    try:
        sql, fields, rows_per_row = staged_source(entry, source, present)
    except ExtensionRefused as e:
        raise ContractLayoutRefused(f"{contract.id}: {e}") from e
    person_level = ""
    try:
        staged = sorted(fields if fields is not None else made_fields(entry))
        check_tagged(f"{entry.id} (staged)", staged, tags=PiiTags.of(contract, staged=True))
    except RowLevelRefused as e:
        if not flag_person_level:  # serving from it: refused. A load being stored carries the flag instead
            raise
        person_level = str(e)
    split = _raw_split(entry)
    expected = expected_rows_sql(entry, source) if rows_per_row is None else None
    if split:
        source = _refuse_unpicked_raw_rows(con, contract, source, split)
    row = con.execute(f"SELECT count(*) FROM {source}").fetchone()  # noqa: S608 - a relation built by the caller
    raw_rows = int(row[0]) if row else 0
    report = _stage_refusing_codebook(con, contract, lambda: run(sql, fields), table=table)
    _refuse_wrong_cardinality(
        con,
        contract,
        table,
        row_count=report.row_count,
        raw_rows=raw_rows,
        rows_per_row=rows_per_row,
        data_only=split is not None,
        expected=expected,
    )
    return replace(report, person_level=person_level)
