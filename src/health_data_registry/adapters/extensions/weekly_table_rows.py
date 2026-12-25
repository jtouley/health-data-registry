"""weekly_table_rows (hook staging): many wide tables, one row per original row and column group.

For a publisher that serves one kind of table as many datasets, each with its own columns (CDC's per-table weekly
NNDSS datasets): the raw layer holds each dataset's column list (``record_kind`` column) and each of its rows whole,
as JSON text (``record_kind`` row). Staging reads what each column means from the publisher's own column name,
``<condition>, <measure>[, flag]``, and makes one row per publisher row and condition, with each figure beside its
own flag. Every value is copied as sent; nothing is computed, filled or dropped.

The groups are told apart by position: the k-th column of one kind (measure, flag or not) in a dataset belongs to
its k-th condition, so each condition has each measure once, in any order within its group. A load is refused when a
column is neither a key, a declared ignored column nor a readable measure, when a dataset's measures don't come
out to one each per condition, or when a column names the condition of a different group of its dataset (columns
listed out of order would otherwise put one disease's figures under another). A cumulative column names its year (``cumulative``'s one group): the later of a
dataset's two years is the current year's running total, the other the previous year's.

The condition is the publisher's own name of the current-figure column, without the footnote marks given in
``footnote_marks`` and with runs of spaces read as one; spellings stay as published.
"""

from __future__ import annotations

from collections.abc import Iterable

from pydantic import Field, field_validator

from health_data_registry.adapters.extensions import Extension, ExtensionLayoutRefused, StagingStep, register
from health_data_registry.source_config import Strict, safe_pattern
from health_data_registry.sql_quoting import quote_ident

# The fields of the two record kinds (adapters.socrata.TABLE_FIELDS).
INPUTS = (
    "record_kind", "table_id", "field", "column_name", "position", "data_type", "publisher_row", "row_sha256",
)  # fmt: skip


class Measure(Strict):
    """One measure a column name can end in: the output column, and the pattern its name matches."""

    into: str = Field(pattern=r"^[a-z][a-z0-9_]{0,40}$")
    pattern: str

    @field_validator("pattern")
    @classmethod
    def _pattern(cls, v: str) -> str:
        return safe_pattern(v)


class Args(Strict):
    # The measure a group's condition name is read from, and that every group has.
    current: Measure
    # Measures some groups have (a table with a median and one without).
    measures: list[Measure] = Field(min_length=1, max_length=16)
    optional: list[str] = Field(default_factory=list)
    # A running total whose name carries its year (one group in the pattern): into, and into + "_previous_year".
    cumulative: Measure
    # The publisher columns holding each row's key: our name -> the field names it goes by.
    keys: dict[str, list[str]] = Field(min_length=1)
    # Columns that are no figure (map points, sort keys), matched whole against the field name.
    ignore_fields: str
    flag_suffix: str = Field(min_length=1, max_length=16)
    footnote_marks: str = Field(min_length=1, max_length=64)
    # Case-status words a condition's name may end in (", Confirmed"), which one column of a group may carry and
    # another not: two names are also compared without them, so a swap between differently worded columns shows.
    status_suffixes: list[str] = Field(default_factory=list, max_length=16)

    @field_validator("ignore_fields")
    @classmethod
    def _ignore(cls, v: str) -> str:
        return safe_pattern(v)

    @field_validator("keys")
    @classmethod
    def _keys(cls, v: dict[str, list[str]]) -> dict[str, list[str]]:
        for name, fields in v.items():
            if not name.isidentifier() or not fields or any(not f.isidentifier() for f in fields):
                raise ValueError("keys name plain columns, each read from plain publisher field names")
        return v

    def values(self) -> list[str]:
        """The figure columns the step makes, in order, without their flags."""
        return [
            self.current.into,
            *(m.into for m in self.measures),
            self.cumulative.into,
            f"{self.cumulative.into}_previous_year",
        ]


def _escaped(text: str) -> str:
    """``text`` as a regular expression (RE2) that matches it, inside a character class or out of one."""
    return "".join("\\" + c if c in "\\^$.|?*+()[]{}-" else c for c in text)


def _uncaptured(pattern: str) -> str:
    """``pattern`` with each plain group made non-capturing; an escaped bracket and a ``(?`` group stay."""
    kept = pattern.replace("\\\\", "\x00").replace("\\(", "\x01").replace("(?", "\x02")
    return kept.replace("(", "(?:").replace("\x02", "(?").replace("\x01", "\\(").replace("\x00", "\\\\")


def _lit(text: str) -> str:
    return "'" + text.replace("'", "''") + "'"


def _columns_sql(args: Args, relation: str) -> str:
    """One row per figure column of each dataset: its measure, whether it is a flag, its condition as named, and the
    number of its group. A column that is neither a key, ignored nor readable is kept with no measure."""
    keys = ", ".join(_lit(f) for fields in args.keys.values() for f in fields)
    measures = [args.current, *args.measures, args.cumulative]
    # A measure's own groups (the cumulative year) are made non-capturing here, so the three groups below are these.
    ends = "|".join(f"(?:{_uncaptured(m.pattern)})" for m in measures)
    marks = f"[{_escaped(args.footnote_marks)}]*"
    flag = f"(,\\s*{_escaped(args.flag_suffix)})?"
    # <condition><comma, or footnote marks and a space><measure><marks><, flag>
    shape = f"(?i)^\\s*(.*?)(?:\\s*,\\s*|{marks}\\s+)({ends})\\s*{marks}\\s*{flag}\\s*$"
    read = f"regexp_extract(name, {_lit(shape)}, ['condition', 'measure', 'flag'])"
    cases = " ".join(
        f"WHEN regexp_full_match(m.measure, {_lit(m.pattern)}, 'i') THEN {_lit(m.into)}" for m in measures
    )
    year = f"regexp_extract(m.measure, {_lit(args.cumulative.pattern)}, 1, 'i')"
    return f"""
  SELECT table_id, field, column_name, pos, m.condition AS condition,
    CASE {cases} END AS measure,
    m.flag <> '' AS is_flag,
    TRY_CAST(CASE WHEN regexp_full_match(m.measure, {_lit(args.cumulative.pattern)}, 'i') THEN {year} END AS INTEGER) AS year
  FROM (
    SELECT table_id, field, column_name, CAST(position AS INTEGER) AS pos,
      {read} AS m
    FROM (
      SELECT *, regexp_replace(column_name, '\\s+', ' ', 'g') AS name FROM {relation}
      WHERE record_kind = 'column' AND field NOT IN ({keys})
        AND data_type NOT IN ('point', 'location')  -- Socrata's map columns: never a figure
        AND NOT regexp_full_match(field, {_lit(args.ignore_fields)})
    )
  )"""  # noqa: S608 - quoted literals and validated patterns


def _groups_sql(args: Args, relation: str) -> str:
    """The columns, each cumulative one named current or previous year, and numbered within its dataset."""
    cum = _lit(args.cumulative.into)
    prev = _lit(f"{args.cumulative.into}_previous_year")
    return f"""
  SELECT table_id, field, column_name, condition, is_flag, year, into_name,
    row_number() OVER (PARTITION BY table_id, into_name, is_flag ORDER BY pos) AS grp
  FROM (
    SELECT *, CASE
        WHEN measure = {cum} AND year < max(year) OVER (PARTITION BY table_id) THEN {prev}
        ELSE measure END AS into_name
    FROM ({_columns_sql(args, relation)})
  )"""  # noqa: S608 - quoted literals


def _checked_sql(args: Args, relation: str) -> str:
    """The columns, or an error naming the first dataset whose columns can't be read as whole groups."""
    needed = [n for n in args.values() if n not in args.optional]
    listed = ", ".join(_lit(n) for n in needed)
    all_names = ", ".join(_lit(n) for n in args.values())
    refused = "weekly_table_rows: dataset "
    # A condition's name as compared: case, spaces, commas and footnote marks aside.
    same = "regexp_replace(lower({}), '[^a-z0-9<]', '', 'g')"
    owns = (
        f"SELECT table_id, grp, {same.format('condition')} AS own FROM ({_groups_sql(args, relation)}) "  # noqa: S608
        f"WHERE into_name = {_lit(args.current.into)} AND NOT is_flag"
    )
    ends = "|".join(_escaped("".join(filter(str.isalnum, s.lower()))) for s in args.status_suffixes)
    bare = f"regexp_replace({{}}, {_lit(f'(?:{ends})$')}, '')" if ends else "{}"
    return f"""
  SELECT g.*, CASE
      WHEN g.into_name IS NULL THEN error({_lit(refused)} || g.table_id || ' has a column whose name is not a figure or a flag: ' || g.column_name)
      WHEN b.bad IS NOT NULL THEN error({_lit(refused)} || g.table_id || ' does not have each measure and its flag once per condition')
      WHEN (x.own IS NOT NULL AND {same.format("g.condition")} <> o.own)
        OR (y.bare IS NOT NULL AND {bare.format(same.format("g.condition"))} <> {bare.format("o.own")}) THEN error({_lit(refused)} || g.table_id || ' has a column listed under another condition: ' || g.column_name)
    END AS _refused
  FROM ({_groups_sql(args, relation)}) g
  LEFT JOIN (
    SELECT table_id, 1 AS bad
    FROM (
      SELECT table_id, into_name, is_flag, count(*) AS n
      FROM ({_groups_sql(args, relation)}) WHERE into_name IS NOT NULL GROUP BY ALL
    )
    GROUP BY table_id
    HAVING count(DISTINCT n) <> 1 OR count(*) FILTER (WHERE into_name IN ({listed})) <> {2 * len(needed)}
      OR count(*) FILTER (WHERE into_name NOT IN ({all_names})) > 0
  ) b USING (table_id)
  LEFT JOIN ({owns}) o ON o.table_id = g.table_id AND o.grp = g.grp
  LEFT JOIN (SELECT DISTINCT table_id, {bare.format("own")} AS bare FROM ({owns})) y
    ON y.table_id = g.table_id AND y.bare = {bare.format(same.format("g.condition"))}
  LEFT JOIN (SELECT DISTINCT table_id, own FROM ({owns})) x
    ON x.table_id = g.table_id AND x.own = {same.format("g.condition")}"""  # noqa: S608 - quoted literals


def _blocks_sql(args: Args, relation: str) -> str:
    """One row per dataset and condition group: its condition and the publisher field of each figure and flag."""
    cells = []
    for name in args.values():
        for is_flag, suffix in ((False, ""), (True, "_flag")):
            want = f"into_name = {_lit(name)} AND " + ("is_flag" if is_flag else "NOT is_flag")
            cells.append(f"max(field) FILTER (WHERE {want}) AS {quote_ident('f_' + name + suffix)}")
    now = f"into_name = {_lit(args.current.into)} AND NOT is_flag"
    label = (
        f"regexp_replace(regexp_replace(regexp_replace(max(condition) FILTER (WHERE {now}), "
        f"{_lit('[' + _escaped(args.footnote_marks) + ']+')}, '', 'g'), '\\s+', ' ', 'g'), '\\s+,', ',', 'g')"
    )
    year = f"max(year) FILTER (WHERE into_name = {_lit(args.cumulative.into)} AND NOT is_flag)"
    return f"""
  SELECT table_id, grp, rtrim(trim({label}), ' ,') AS condition,
    max(column_name) FILTER (WHERE {now}) AS column_name,
    CAST({year} AS VARCHAR) AS cumulative_year,
    {", ".join(cells)}
  FROM ({_checked_sql(args, relation)})
  WHERE _refused IS NULL
  GROUP BY table_id, grp"""  # noqa: S608 - quoted identifiers and literals


def _data_sql(args: Args, relation: str) -> str:
    """The publisher rows, their cells by field name. Every other column of the relation (a row's dataset and the
    provenance a load adds) is handed on; the record fields that only describe a column are not."""
    dropped = ", ".join(quote_ident(f) for f in INPUTS if f != "table_id")
    return f"""SELECT * EXCLUDE ({dropped}), from_json(publisher_row, '"MAP(VARCHAR, VARCHAR)"') AS cells
    FROM {relation} WHERE record_kind = 'row'"""  # noqa: S608 - a relation the caller built


def outputs(args: Args) -> list[str]:
    figures = [f for name in args.values() for f in (name, f"{name}_flag")]
    return [*args.keys, "condition", *figures, "cumulative_year", "column_name", "table_id"]


def staging(args: Args, relation: str, fields: Iterable[str]) -> StagingStep:
    missing = [f for f in INPUTS if f not in set(fields)]
    if missing:
        raise ExtensionLayoutRefused(f"the load no longer has the field {', '.join(missing)}")
    keys = [
        "coalesce(" + ", ".join(f"d.cells[{_lit(f)}]" for f in names) + f") AS {quote_ident(name)}"
        for name, names in args.keys.items()
    ]
    figures = [
        f"d.cells[b.{quote_ident('f_' + name + suffix)}] AS {quote_ident(name + suffix)}"
        for name in args.values()
        for suffix in ("", "_flag")
    ]
    select = ", ".join(
        [*keys, "b.condition", *figures, "b.cumulative_year", "b.column_name", "d.* EXCLUDE (cells)"]
    )
    blocks = _blocks_sql(args, relation)
    sql = f"(SELECT {select} FROM ({_data_sql(args, relation)}) d JOIN ({blocks}) b USING (table_id))"  # noqa: S608
    # A dataset with rows but no readable column group would make no row, so each such row still counts one and the
    # load is refused.
    expected = (
        f"SELECT sum(coalesce(b.n, 1)) FROM ({_data_sql(args, relation)}) d LEFT JOIN "  # noqa: S608
        f"(SELECT table_id, count(*) AS n FROM ({blocks}) GROUP BY ALL) b USING (table_id)"
    )
    return StagingStep(
        sql=sql,
        fields=tuple(outputs(args)),
        rows_per_row=None,
        expected_rows=expected,
        raw_sha256_field="row_sha256",
    )


def input_fields(args: Args) -> list[str]:
    return list(INPUTS)


EXTENSION = register(
    Extension(
        name="weekly_table_rows",
        hook="staging",
        args_model=Args,
        run=staging,
        summary="Many wide tables, each with its own columns, become one row per original row and condition, the "
        "columns read from their published names; every value is copied as published.",
        input_fields=input_fields,
        added_fields={
            "record_kind": "'column' for one entry of a dataset's column list, 'row' for one of its rows",
            "table_id": "The publisher's id of the dataset the record was read from",
            "position": "The column's position in the dataset's column list, from 0",
            "publisher_row": "The publisher's row whole, as JSON text, every value as sent",
            "row_sha256": "The sha256 of the two responses the row was read from, separated by a space: the "
            "dataset's column list, then the page of rows",
        },
    )
)
