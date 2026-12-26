"""Draft a new source's synthetic transform fixture from its contract, for a person to read and correct.

    uv run python -m scripts.draft_fixture <dataset id>

It writes the three files under tests/fixtures/transform (LATEST, the manifest and the raw records), only where the
source has none, and never overwrites one. Every value comes from what the contract and catalog declare (types,
formats, missing codes, flag codes, listed values, keys, totalRows, places, `examples`, condition labels), written
as text as a publisher sends it, with made-up round numbers. Nothing is fetched. It then checks the draft against the
contract and says what it couldn't meet. It is not part of `make contracts`: rows no one has read hide the cases a
fixture is for, so read them, and add the ones the source's own quirks need.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import duckdb
import sqlglot
from sqlglot import exp

from health_data_registry import live, quality, staging
from health_data_registry import transform_gen as tg
from health_data_registry.registry import Column, Dataset, load_registry
from health_data_registry.sql_quoting import quote_ident

Row = dict[str, str | None]

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = Path("tests/fixtures/transform")
RUN_DATE = "2026-01-08"
FLAG_ROWS = 3
_PLACES = {
    "state_name": (
        "Michigan",
        "Ohio",
        "Texas",
        "Alaska",
        "Florida",
        "Iowa",
        "New York",
        "Utah",
        "Maine",
        "Idaho",
    ),
    "iso3": ("USA", "CAN", "MEX", "BRA", "FRA", "KEN", "IND", "JPN", "PER", "EGY"),
    "states": ("26", "39", "48", "02", "12", "19", "36", "49", "23", "16"),
    "counties": ("163", "161", "125", "035", "049", "153", "061", "029", "005", "001"),
    "county_fips": ("26163", "39161", "26125", "39035", "26049", "39153", "26061", "39029", "26005", "39001"),
}


def draft(ds: Dataset) -> list[Row]:
    """The rows: a total row where totalRows is declared, then an ordinary one, one with its optional measures "0",
    one with them empty, and one per flag code (up to FLAG_ROWS a column). Refuses a source with a staging extension,
    whose raw layout (a wide or coded file) the contract's columns don't describe."""
    if ds.entry.source.extensions and staging.made_fields(ds.entry):
        raise ValueError(
            f"{ds.id} is read through a staging extension, so its raw fields aren't the contract's columns: write its "
            "fixture by hand from the publisher's layout."
        )
    return _Drafter(ds).rows()


class _Drafter:
    def __init__(self, ds: Dataset) -> None:
        self.ds, self.contract = ds, ds.contract
        props = (self.contract.raw.get("schema") or [{}])[0].get("properties") or []
        self.examples = {str(p["name"]): [str(v) for v in p.get("examples") or []] for p in props}
        self.total = _satisfying(self.contract.total_rows)
        self.total_labels = _labels_of(self.contract.total_rows)
        self.key = tg.primary_key(self.contract)
        # One column per publisher field: a flag that shares its number's field (inlineCodes) is filled by the flag
        # rows below.
        self.columns = [c for c in self.contract.columns if staging.inline_number(self.contract, c) is None]

    def rows(self) -> list[Row]:
        kinds: list[tuple[str, Column | None, str]] = [("total", None, "")] if self.total else []
        kinds += [("ordinary", None, ""), ("zero", None, ""), ("empty", None, "")]
        kinds += [
            ("flag", c, code) for c in self.contract.columns for code, _meaning in c.flag_codes[:FLAG_ROWS]
        ]
        # An xlsx load also carries each cell's number format; General is the one a plain cell has.
        formats = dict.fromkeys(tg.number_format_fields(self.ds), "General")
        return [{**self._row(i, *kind), **formats} for i, kind in enumerate(kinds)]

    def _row(self, i: int, kind: str, flag: Column | None, code: str) -> Row:
        row: Row = {}
        rest = i
        for c in self.columns:
            choices = self._choices(c)
            if c.name in self.key and choices:
                # Keys: a mixed-radix count of the row number over the listed values, the rest to the open columns.
                value: str | None = choices[rest % len(choices)]
                rest //= len(choices)
            elif choices:
                value = choices[i % len(choices)]
            else:
                value = _made_up(c, rest if c.name in self.key else i, self._shares(c))
            row[c.source_field] = "" if c.flag_codes else value
        self._set_measures(row, kind)
        if flag is not None:
            self._set_flag(row, flag, code)
        if kind == "total":
            for name, text in self.total.items():
                row[self.contract.column(name).source_field] = text
        return row

    def _set_measures(self, row: Row, kind: str) -> None:
        if kind not in ("zero", "empty"):
            return
        for c in self.columns:
            if c.role == "measure" and not c.required and c.name not in self.key:
                empty = c.missing_codes[0] if c.missing_codes else ""
                row[c.source_field] = _formatted(c, 0) if kind == "zero" else empty

    def _set_flag(self, row: Row, flag: Column, code: str) -> None:
        number = next((c for c in self.columns if c.name == flag.flag_for), None)
        if number is not None:
            row[number.source_field] = ""
        row[flag.source_field] = code

    def _choices(self, c: Column) -> list[str]:
        """The values the contract or catalog lists for this column, best first; empty where it lists none."""
        listed = (
            [str(v) for r in self.contract.quality if r.column == c.name for v in r.valid_values]
            or [code for code, _meaning in c.code_list]
            or list(c.enum)
            or self._conditions(c)
            or self._places(c)
            or [v for v in self.examples.get(c.name, []) if _reads(c, v)]
        )
        if c.physical_type in ("BIGINT", "INTEGER", "DOUBLE") and c.role == "measure":
            return []  # a measure gets a made-up round number
        # A value that marks total rows belongs to the total row alone.
        return [v for v in dict.fromkeys(listed) if (c.name, v) not in self.total_labels]

    def _shares(self, c: Column) -> bool:
        """True where every example of a decimal column is at most 1: a share or a rank, not a count or percent."""
        given = [v for v in self.examples.get(c.name, []) if _reads(c, v)]
        return c.physical_type == "DOUBLE" and bool(given) and all(abs(_number(c, v)) <= 1 for v in given)

    def _conditions(self, c: Column) -> list[str]:
        conditions = self.ds.entry.conditions
        if conditions.dimension is None or self.ds.semantic.dimension(conditions.dimension).column != c.name:
            return []
        return list(conditions.labels)

    def _places(self, c: Column) -> list[str]:
        cd = self.contract.conformed
        if cd is None:
            return []
        if cd.match == "fips":
            if c.name == cd.state_column:
                return list(_PLACES["states"])
            if c.name == cd.county_column:
                return list(_PLACES["counties" if cd.state_column else "county_fips"])
        if c.name != cd.column:
            return []
        if cd.match == "label":
            return [p.label for p in cd.places if p.label]
        return list(_PLACES.get(cd.match, ()))


def _satisfying(predicate: str | None) -> dict[str, str]:
    """Column values that make a totalRows predicate true, as far as equalities, IN lists, IS NULL, AND and OR go."""
    if not predicate:
        return {}
    found: dict[str, str] = {}
    pending: list[Any] = [sqlglot.parse_one(predicate, dialect="duckdb", into=exp.Condition)]
    while pending:
        node = pending.pop()
        if isinstance(node, exp.And):
            pending += [node.this, node.expression]
        elif isinstance(node, exp.Or | exp.Paren):
            pending.append(node.this)
        else:
            found.update(_atom(node))
    return found


def _atom(node: Any) -> dict[str, str]:
    column = node.this.find(exp.Column) if node.this is not None else None
    if column is None:
        return {}
    if isinstance(node, exp.Is):
        return {column.name: ""}
    literal = node.expression if isinstance(node, exp.EQ) else next(iter(node.expressions), None)
    return {column.name: str(literal.this)} if isinstance(literal, exp.Literal) else {}


def _labels_of(predicate: str | None) -> set[tuple[str, str]]:
    """Every (column, text) a totalRows predicate compares for equality: the values that mark a total."""
    if not predicate:
        return set()
    tree = sqlglot.parse_one(predicate, dialect="duckdb", into=exp.Condition)
    found: set[tuple[str, str]] = set()
    for node in tree.find_all(exp.EQ, exp.In):
        column = node.this.find(exp.Column)
        literals = [node.expression] if isinstance(node, exp.EQ) else node.expressions
        found.update((column.name, str(x.this)) for x in literals if column and isinstance(x, exp.Literal))
    return found


def _number(c: Column, text: str) -> float:
    """The number an example gives, without the grouping and percent sign its column declares."""
    text = text.strip("()") if c.in_parentheses else text
    return float(staging.ungroup(text, c.thousands_separator).removesuffix("%" if c.percent_sign else ""))


def _reads(c: Column, text: str) -> bool:
    """Whether an example reads as the column's type (the draft is checked by staging itself afterwards)."""
    if c.physical_type == "VARCHAR":
        return True
    if c.physical_type == "BOOLEAN":
        return text.lower() in ("true", "false")
    try:
        if c.physical_type not in ("DATE", "TIMESTAMP"):
            _number(c, text)
        elif c.date_format:
            time.strptime(text, c.date_format)
        else:
            dt.datetime.fromisoformat(text)
    except ValueError:
        return False
    return True


def _formatted(c: Column, number: int | float) -> str:
    text = f"{number:,}".replace(",", c.thousands_separator) if c.thousands_separator else str(number)
    text = text + "%" if c.percent_sign else text
    return f"({text})" if c.in_parentheses else text


def _made_up(c: Column, i: int, share: bool) -> str:
    """A plainly synthetic value of the column's type; `i` makes it differ from row to row."""
    name = c.name.lower()
    if c.physical_type in ("DATE", "TIMESTAMP"):
        day = dt.datetime(2024, 1, 6, tzinfo=dt.UTC) + dt.timedelta(weeks=i)  # written without its zone
        return day.strftime(c.date_format) if c.date_format else day.strftime("%Y-%m-%dT00:00:00.000")
    if c.physical_type == "BOOLEAN":
        return "false" if i % 2 else "true"
    special: tuple[tuple[str, Callable[[], int]], ...] = (
        ("year", lambda: 2024 - i),
        ("week", lambda: i % 52 + 1),
        ("month", lambda: i % 12 + 1),
    )
    calendar = (
        None if c.role == "measure" else next((value() for word, value in special if word in name), None)
    )
    if c.physical_type == "VARCHAR":
        return str(calendar) if calendar is not None else f"Example {c.name} {i + 1}"
    if calendar is not None:
        return str(calendar)
    if c.physical_type != "DOUBLE":
        return _formatted(c, (i + 1) * 100)
    return _formatted(c, (i % 9 + 1) / 10 if share else (i % 9 + 1) * 10.0)


def problems(ds: Dataset, rows: list[Row]) -> list[str]:
    """What the draft doesn't meet of its contract, each in plain words: error rules, values that can't be read,
    repeated keys and unmarked total rows."""
    fields = sorted({c.source_field for c in ds.contract.columns})
    con = duckdb.connect()
    live._raw_table(con, "raw", fields)
    live._insert(con, "raw", fields, [[r.get(f) for f in fields] for r in rows])
    staged = staging.stage_checked(con, ds.contract, "raw", table="t", present=set(fields), entry=ds.entry)
    found = [
        f"{n} row(s) have no readable value in {col}: {why}. Add `examples` to {col}."
        for col, why, n in staged.staging.problems
    ]
    found += _rule_problems(ds, staged.quality)
    key = tg.primary_key(ds.contract)
    if key:
        columns = ", ".join(quote_ident(k) for k in key)
        repeated = " ".join(["SELECT 1 FROM t GROUP BY", columns, "HAVING count(*) > 1"])
        if con.execute(repeated).fetchone():
            found.append(
                f"Rows repeat the key ({', '.join(key)}): add more `examples` to one of its columns."
            )
    if total := ds.contract.total_rows:
        sql = " ".join(["SELECT coalesce((", total, "), false) FROM t"])
        marked = [m for (m,) in con.execute(sql).fetchall()]
        if marked[:2] != [True, False]:  # the draft's first row is its total row, the second an ordinary one
            found.append(
                f"The first row should be a total row and the second not ({total}): correct them by hand."
            )
    return found


def _rule_problems(ds: Dataset, report: quality.QualityReport) -> list[str]:
    rules = {r.id: r for r in quality.rules_for(ds.contract)}
    found = [f"The rule {e['test']} can't run on the draft: {e['error']}" for e in report.rule_errors]
    for result in report.results:
        rule = rules[result["test"]]
        # A whole-load rule states what the publisher's finished table holds, which a few rows can't.
        if result["status"] == "pass" or result["severity"] == "warn" or rule.whole_load:
            continue
        columns = [rule.column] if rule.column else [
            c.name for c in ds.contract.columns if c.name in (rule.query or "")
        ]  # fmt: skip
        found.append(
            f'The draft fails the rule "{rule.description}" (it {rule.bound_text()}; found '
            f"{result['observed']}). Give `examples` in the contract, or correct by hand: "
            f"{', '.join(columns) or 'its columns'}."
        )
    return found


def write(ds: Dataset, root: Path = ROOT) -> list[Path]:
    """Write the draft's three files under `root`, only when the source has no fixture at all."""
    base = root / FIXTURES
    for folder in (base / "datasets" / ds.id, base / "raw_records" / ds.id):
        if folder.exists():
            raise FileExistsError(f"{ds.id} already has a fixture ({folder}); it is never overwritten")
    rows = draft(ds)
    digits = hashlib.sha256(ds.id.encode()).hexdigest()[:12]
    snapshot = f"20260108T000000Z-{digits}"
    manifest = {
        "dataset": ds.id,
        "snapshot_id": snapshot,
        "contract_version": "synthetic",
        "semantic_version": "synthetic",
        "catalog_status": "draft",
        "retrieved_at": f"{RUN_DATE}T00:00:00+00:00",
        "source_urls": [f"https://example.invalid/synthetic/{ds.id}.json"],
        "raw_sha256": [hashlib.sha256(ds.id.encode()).hexdigest()],
        "row_count": len(rows),
        "licence": "synthetic",
        "redistribution": ds.entry.licence.redistribution,
        "partial": False,
    }
    dataset = base / "datasets" / ds.id
    files = {
        dataset / "LATEST": f"{snapshot}\n",
        dataset / f"run_date={RUN_DATE}" / snapshot / "manifest.json": json.dumps(manifest, indent=2) + "\n",
        base / "raw_records" / ds.id / f"{snapshot}.ndjson": "".join(json.dumps(r) + "\n" for r in rows),
    }
    for path, text in files.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("x", encoding="utf-8") as out:
            out.write(text)
    return list(files)


def main(argv: list[str]) -> int:
    if len(argv) != 1:
        print("usage: python -m scripts.draft_fixture <dataset id>", file=sys.stderr)
        return 2
    ds = load_registry(ROOT).get(argv[0])
    try:
        files = write(ds)
    except (FileExistsError, ValueError) as e:
        print(e, file=sys.stderr)
        return 1
    print("Wrote a draft to read and correct:", *(str(p.relative_to(ROOT)) for p in files), sep="\n  ")
    for line in problems(ds, draft(ds)):
        print(f"- {line}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
