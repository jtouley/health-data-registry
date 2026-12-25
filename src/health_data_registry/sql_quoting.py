"""One SQL identifier quoter, shared by every module that writes SQL text (#9).

DuckDB, like standard SQL, quotes an identifier in double quotes and writes a double quote inside one twice. Each
module used to carry its own copy of this; they now all import it from here, so a fix lands everywhere at once.
sql_guard.py keeps its own checks: it parses SQL rather than writing it.
"""

from __future__ import annotations


def quote_ident(ident: str) -> str:
    """`ident` as a double-quoted SQL identifier: `a"b` becomes `"a""b"`. Every name is quoted, so a column called
    `select` or `2024 cases` is read as a name, never as SQL."""
    return '"' + ident.replace('"', '""') + '"'


def quote_literal(value: str) -> str:
    """`value` as a single-quoted SQL string literal: `a'b` becomes `'a''b'`."""
    return "'" + value.replace("'", "''") + "'"
