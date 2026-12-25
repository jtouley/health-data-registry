"""#9: one SQL identifier quoter, shared by every module that writes SQL text."""

from __future__ import annotations

import ast
import re
from pathlib import Path

import duckdb

from health_data_registry.sql_quoting import quote_ident

SRC = Path(__file__).resolve().parents[1] / "src" / "health_data_registry"


def test_a_quoted_name_is_read_as_a_name_never_as_sql() -> None:
    assert quote_ident('a"b') == '"a""b"'
    con = duckdb.connect()
    for name in ['a"b', "select", "2024 cases", 'x"; DROP TABLE t; --']:
        con.execute(f"CREATE TABLE t AS SELECT 1 AS {quote_ident(name)}")
        assert [d[0] for d in con.execute("SELECT * FROM t").description] == [name]
        con.execute("DROP TABLE t")


def test_no_module_keeps_a_copy_of_its_own() -> None:
    copy = re.compile(r"^def _q\(|\.replace\('\"', '\"\"'\)", re.M)
    copies = [
        str(p.relative_to(SRC))
        for p in SRC.rglob("*.py")
        if p.name != "sql_quoting.py" and copy.search(p.read_text(encoding="utf-8"))
    ]
    assert copies == []


def test_the_quoter_is_pure_so_the_adapter_extensions_may_use_it() -> None:
    """The extensions import only pure modules (tests/adapters/test_factory_guards.py lists quoting): it imports
    nothing but __future__."""
    tree = ast.parse((SRC / "sql_quoting.py").read_text(encoding="utf-8"))
    names = [a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names]
    names += [n.module or "" for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)]
    assert names == ["__future__"]
