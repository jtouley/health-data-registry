"""The live read's mart checks give dbt's verdicts, on the fixture marts and on marts broken to fail each check.

`make transform` runs this after the fixture build (#571). The live read never runs dbt: it ports each live mart's
dbt tests (transform/macros/generic_tests.sql, dbt's accepted_values, dbt_expectations' row-count check) to quality
rules by hand (live._check_rule). `make transform` already checks that the models' SQL is the same; this checks the
tests. For every live-only mart in live_models.yml it runs, on a copy of the fixture build's DuckDB file:

    dbt's verdict    each test's compiled SQL from transform/target (the rows it returns: none passes; otherwise
                     the test's severity, warn or fail), straight in DuckDB
    the live verdict quality.run_rules(..., live.mart_rules(...)) on the same mart

first on the mart as built, then once per check on a copy of the mart altered to break that check (a row removed,
an undeclared value, a column emptied, a key repeated, a place read at a second level). Each pair must agree, and a
broken check must not pass. Not-null columns are enforced constraints in dbt, not tests, so they have no compiled
test to compare and are left out here (live._check_rule counts their empty rows the same way).

One difference is on purpose, for one column: a live-only mart's place_key. Its relationships test reads
dim_place, which the live read never has, and a place_key that `make contracts` wrote is in the dbt mart alone, so
the live read runs neither that test nor its not-null. Every other dbt test of a live mart must have its live
check.

Nothing it writes is kept. Exit 1, naming each check, when a pair differs, a broken check still passes or a check
has no way to be broken; and when no mart has checks at all.
"""

from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path
from typing import Any

import duckdb
import yaml

from health_data_registry import live, quality

ROOT = Path(__file__).resolve().parent.parent
TARGET = ROOT / "transform" / "target"
GOOD_DB = TARGET / "ci.duckdb"
LIVE_MODELS = ROOT / "src" / "health_data_registry" / "live_models.yml"
UNDECLARED = "a value no contract declares"


def _q(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _compiled_tests() -> dict[str, tuple[str, str]]:
    """Each data test's name: its compiled SQL and severity, from the fixture build's manifest."""
    manifest = json.loads((TARGET / "manifest.json").read_text(encoding="utf-8"))
    out = {}
    for node in manifest["nodes"].values():
        if node.get("resource_type") != "test" or not node.get("compiled_path"):
            continue
        path = ROOT / "transform" / node["compiled_path"]
        if path.is_file():
            out[node["name"]] = (path.read_text(encoding="utf-8"), str(node["config"]["severity"]).lower())
    return out


def _sql(*parts: str) -> str:
    """One statement from its parts: SQL words as literals, identifiers quoted by _q, values as parameters."""
    return " ".join(parts)


def _dbt_verdict(con: duckdb.DuckDBPyConnection, sql: str, severity: str) -> str:
    """dbt's verdict on a data test: its compiled SQL returns the rows that break it (dbt's count(*) != 0)."""
    (n,) = con.execute(_sql("SELECT count(*) FROM (", sql, ") AS t")).fetchone() or (0,)
    return "pass" if n == 0 else ("warn" if severity == "warn" else "fail")


def _live_verdicts(
    con: duckdb.DuckDBPyConnection, mart: str, rules: tuple[quality.Rule, ...]
) -> dict[str, str]:
    report = quality.run_rules(con, mart, list(rules))
    if report.rule_errors:
        raise RuntimeError(f"{mart}: the live checks could not run: {report.rule_errors}")
    return {r["test"]: r["status"] for r in report.results}


def _copy(con: duckdb.DuckDBPyConnection, to: str, frm: str) -> None:
    con.execute(_sql("CREATE OR REPLACE TABLE", to, "AS SELECT * FROM", frm))


def _break(con: duckdb.DuckDBPyConnection, table: str, check: dict[str, Any]) -> bool:
    """Alter `table` (a copy of the mart) so that `check` must fail; False when the check has no such break."""
    kind, col = check["test"], _q(str(check.get("column") or ""))
    first = _sql("WHERE rowid = (SELECT min(rowid) FROM", table, ")")
    if kind == "rows_match":
        con.execute(_sql("DELETE FROM", table, first))
    elif kind == "accepted_values":
        con.execute(_sql("UPDATE", table, "SET", col, "= ?", first), [UNDECLARED])
    elif kind == "not_all_empty":
        con.execute(_sql("UPDATE", table, "SET", col, "= NULL"))
    elif kind == "one_row_per_key":
        con.execute(_sql("INSERT INTO", table, "SELECT * FROM", table, "LIMIT 1"))
    elif kind == "one_level_per_place":
        place, level = _q(check["place"]), _q(check["level"])
        other = _sql("SELECT * REPLACE ('a second level' AS", level, ") FROM", table)
        con.execute(_sql("INSERT INTO", table, other, "WHERE", place, "IS NOT NULL LIMIT 1"))
    else:
        return False
    return True


def _open_copy(work: Path) -> duckdb.DuckDBPyConnection:
    """A connection to a scratch copy of the fixture build, attached as "ci" (the compiled tests name "ci"."marts")."""
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True)
    copy = work / "ci.duckdb"
    shutil.copyfile(GOOD_DB, copy)
    con = duckdb.connect()
    con.execute(_sql("ATTACH", "'" + str(copy).replace("'", "''") + "'", "AS ci"))
    return con


def _broken_problems(
    con: duckdb.DuckDBPyConnection,
    ds_id: str,
    name: str,
    checks: list[dict[str, Any]],
    rules: tuple[quality.Rule, ...],
    compiled: dict[str, tuple[str, str]],
) -> tuple[list[str], int]:
    """Break the mart once per check, on a copy restored after each: dbt and the live read must agree, never pass."""
    built, original = f"ci.marts.{_q(name)}", _q(f"{name}__original")
    problems: list[str] = []
    broken = 0
    for c in checks:
        _copy(con, original, built)
        if not _break(con, built, c):  # a new kind in live._check_rule needs its break in _break
            problems.append(
                f"{ds_id} {c['id']}: no way to break a {c['test']} check, so it is never seen failing"
            )
            continue
        _copy(con, _q(name), built)
        dbt = _dbt_verdict(con, *compiled[c["id"]])
        got = _live_verdicts(con, name, rules)[c["id"]]
        broken += 1
        if dbt != got or dbt == "pass":
            problems.append(f"{ds_id} {c['id']}: broken, dbt {dbt}, the live read {got}")
        _copy(con, built, original)
    return problems, broken


def _mart_problems(
    con: duckdb.DuckDBPyConnection, ds_id: str, mart: dict[str, Any], compiled: dict[str, tuple[str, str]]
) -> tuple[list[str], int, int]:
    """One live mart's checks against dbt's tests: as built, then broken. Its problems and both counts."""
    name = str(mart["name"])
    (inter,) = {c["compare"] for c in mart["checks"] if c.get("compare")}
    rules = live.mart_rules(mart, inter)
    checks = [c for c in mart["checks"] if c["test"] != "not_null"]
    missing = [c["id"] for c in checks if c["id"] not in compiled]
    if missing:
        return [f"{name}: dbt compiled no test named {missing}"], 0, 0
    con.execute(_sql("CREATE OR REPLACE VIEW", _q(inter), "AS SELECT * FROM", "ci.intermediate." + _q(inter)))
    _copy(con, _q(name), f"ci.marts.{_q(name)}")
    before = _live_verdicts(con, name, rules)
    problems = []
    for c in checks:
        dbt = _dbt_verdict(con, *compiled[c["id"]])
        if dbt != before[c["id"]]:
            problems.append(f"{ds_id} {c['id']}: dbt {dbt}, the live read {before[c['id']]} (as built)")
    more, broken = _broken_problems(con, ds_id, name, checks, rules, compiled)
    return problems + more, len(checks), broken


def _on_purpose(node: dict[str, Any]) -> bool:
    """The dbt tests of a live mart with no live check, on purpose, all on place_key: its relationships test (it reads
    dim_place) and the not-null of a key `make contracts` wrote, which the live read's mart doesn't have."""
    kind = (node.get("test_metadata") or {}).get("name")
    return node.get("column_name") == "place_key" and kind in ("relationships", "not_null")


def _unported(mart: dict[str, Any]) -> list[str]:
    """dbt's tests of a live mart that the live read runs no check for, the one on purpose apart."""
    manifest = json.loads((TARGET / "manifest.json").read_text(encoding="utf-8"))
    ported = {str(c["id"]) for c in mart["checks"]}
    return [
        f"{mart['name']}: dbt runs {node['name']} and the live read has no check for it"
        for node in manifest["nodes"].values()
        if node.get("resource_type") == "test"
        and str(node.get("attached_node") or "").endswith(f".{mart['name']}")
        and node["name"] not in ported
        and not _on_purpose(node)
    ]


def main() -> int:
    if not GOOD_DB.is_file():
        print(f"run the fixture build first (make transform): {GOOD_DB} is missing")
        return 1
    work = TARGET / "live-parity"
    con = _open_copy(work)
    compiled = _compiled_tests()
    spec = yaml.safe_load(LIVE_MODELS.read_text(encoding="utf-8"))
    problems: list[str] = []
    compared = broken = 0
    for ds_id, ds in spec["datasets"].items():
        for mart in [m for m in ds["models"] if "checks" in m]:
            found, n_compared, n_broken = _mart_problems(con, ds_id, mart, compiled)
            problems += found + _unported(mart)
            compared += n_compared
            broken += n_broken
    con.close()
    shutil.rmtree(work, ignore_errors=True)
    if compared == 0:
        problems.append(f"no live mart in {LIVE_MODELS.name} has checks, so nothing was compared")
    if problems:
        print("the live read's mart checks and dbt's tests disagree:\n  " + "\n  ".join(problems))
        return 1
    print(f"ok  live mart checks: {compared} agree with dbt as built, {broken} agree once broken")
    return 0


if __name__ == "__main__":
    sys.exit(main())
